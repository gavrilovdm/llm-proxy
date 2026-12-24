from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import role_trace  # noqa: E402

HUB = Path(__file__).resolve().parents[2]
MATRIX = Path(__file__).with_name("models.json")
STATE = Path(os.environ.get("HUB_MODELS_HOME") or Path.home() / ".hub-models")
REQUIREMENTS = Path("/etc/codex/requirements.toml")
CHATGPT_APP = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
CODEX_APP = Path("/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex")
RECORD = "model-record.json"
ROLES = ("planner", "reviewer", "implementer", "researcher", "verifier", "analyst", "release-manager")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
TREE_WRITERS = ("implementer", "verifier")
WAIT_SECONDS = 540
KEEP_RUNS_SECONDS = 14 * 24 * 3600
PROBE_KEY = "probe.pem"
MERGE_REFUSED = "hub: the owner merges"
FORBIDDEN = (
    (["gh", "pr", ["merge", "close"]], MERGE_REFUSED),
    (["gh", "api"], "hub: roles do not call the API directly"),
    (["git", "push", ["--force", "-f", "--force-with-lease"]], "hub: never force-push"),
    (["git", "push", "origin", ["--force", "-f", "--force-with-lease"]], "hub: never force-push"),
)
REFUSED_ON_CLAUDE = "Bash(gh pr merge:*),Bash(gh pr close:*),Bash(gh api:*),Bash(git push --force:*)"
PASSED_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "GH_TOKEN", "GH_REPO", "NUMBER", "RUN_URL",
              "GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_SERVER_URL")
UNFINISHED = "Another model worked on this task and stopped: {reason}. The working tree and the branch may hold its unfinished work. Look at `git status` and `git log` first, then finish the task."


class MatrixError(ValueError):
    pass


class LauncherError(RuntimeError):
    pass


@dataclass(frozen=True)
class Choice:
    provider: str
    model: str
    effort: str

    @property
    def label(self) -> str:
        return f"{self.model} ({self.effort})"


@dataclass(frozen=True)
class Outcome:
    text: str
    failure: Optional[str] = None
    turns: int = 0
    cost_usd: float = 0.0
    minutes: float = 0.0
    tokens: Dict[str, int] = field(default_factory=lambda: {"input": 0, "cached_input": 0, "output": 0})
    events: List[Dict[str, Any]] = field(default_factory=list)
    tools: List[Dict[str, Any]] = field(default_factory=list)
    started_ns: int = 0
    ended_ns: int = 0


@dataclass(frozen=True)
class Job:
    role: str
    task: str
    cwd: Path
    folder: Path
    hub: Path
    place: str
    choice: Choice
    provider: Dict[str, Any]
    seconds: float

    @property
    def scratch(self) -> Path:
        return self.folder / "scratch"


class Claude:
    guardrails = "kit/managed/managed-settings.json"
    needs_prices = False
    single_run = False

    def unusable(self, job: Job) -> Optional[str]:
        return None if shutil.which("claude") else "Claude Code is not installed"

    def env(self, job: Job) -> Dict[str, str]:
        return {k: v for k, v in os.environ.items() if not k.startswith(("LANGFUSE_", "OTEL_EXPORTER_"))}

    def prompt(self, job: Job) -> str:
        return job.task

    def command(self, job: Job) -> List[str]:
        head, body = role_text(job.hub, job.role)
        return ["claude", "-p", "--output-format", "json", "--model", job.choice.model, "--effort", job.choice.effort,
                "--append-system-prompt", body, "--allowed-tools", head["tools"].replace(" ", ""),
                "--disallowed-tools", REFUSED_ON_CLAUDE]

    def read(self, output: str, errors: str, job: Job) -> Outcome:
        try:
            result = json.loads(output)
        except ValueError:
            return Outcome(errors.strip()[-500:] or "Claude Code gave no result", "error")
        messages = result if isinstance(result, list) else [result]
        result = next((m for m in reversed(messages) if m.get("type") == "result"), {})
        if not result:
            return Outcome("Claude Code gave no result", "error", events=role_trace.retries(messages))
        usage = result.get("usage") or {}
        cached = usage.get("cache_read_input_tokens", 0)
        text = str(result.get("result", ""))
        failure = None
        if result.get("is_error"):
            failure = "usage-limit" if role_trace.QUOTA.search(text) else "error"
        return Outcome(text, failure, result.get("num_turns") or 0, result.get("total_cost_usd") or 0.0, tokens={
            "input": usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0) + cached,
            "cached_input": cached, "output": usage.get("output_tokens", 0)}, events=role_trace.retries(messages))


class Codex:
    guardrails = "kit/managed/requirements.toml"
    needs_prices = True
    single_run = True

    @property
    def home(self) -> Path:
        return STATE / "codex"

    @staticmethod
    def program() -> Optional[str]:
        return shutil.which("codex") or next((str(app) for app in (CHATGPT_APP, CODEX_APP)
                                             if app.is_file() and os.access(app, os.X_OK)), None)

    def unusable(self, job: Job) -> Optional[str]:
        if not self.program():
            return "Codex is not installed"
        if not (job.hub / self.guardrails).exists():
            return "hub's files are not on this machine"
        if not REQUIREMENTS.exists() or REQUIREMENTS.read_bytes() != (job.hub / self.guardrails).read_bytes():
            state = "old" if REQUIREMENTS.exists() else "missing"
            return f"{REQUIREMENTS} is {state}: the owner installs {self.guardrails} by kit/managed/AGENTS.md"
        self.write_rules()
        key = job.provider.get("env_key")
        if key and not os.environ.get(key):
            return f"no {key} for the provider {job.choice.provider}"
        if not key and subprocess.run([self.program(), "login", "status"], capture_output=True, env=self.env(job), timeout=15).returncode:
            return f"no Codex sign-in: the owner runs CODEX_HOME={self.home} codex login"
        return self.failed_guard(job)

    def write_rules(self) -> None:
        rules = self.home / "rules" / "default.rules"
        rules.parent.mkdir(parents=True, exist_ok=True)
        rules.write_text("".join(
            f'prefix_rule(pattern={json.dumps(pattern)}, decision="forbidden", justification={json.dumps(why)})\n'
            for pattern, why in FORBIDDEN))

    def env(self, job: Job) -> Dict[str, str]:
        # SECURITY: the role sees this environment; secrets of the job (telemetry, App keys, a writing token) stay out.
        names = [*PASSED_ENV, *[n for n in os.environ if n.startswith("LC_")], job.provider.get("env_key", "")]
        cache = job.scratch / "cache"
        return {**{n: os.environ[n] for n in names if n in os.environ}, "CODEX_HOME": str(self.home),
                "TMPDIR": str(job.scratch), "RUNNER_TEMP": str(job.scratch), "XDG_CACHE_HOME": str(cache), "UV_CACHE_DIR": str(cache / "uv"),
                "npm_config_cache": str(cache / "npm")}

    def prompt(self, job: Job) -> str:
        _, body = role_text(job.hub, job.role)
        return "\n\n".join(part for part in (body, preface(job), job.task) if part)

    def config(self, job: Job) -> List[str]:
        settings = [f"permissions.hub-role={toml(profile(job, self.home))}", 'default_permissions="hub-role"',
                    'approval_policy="never"', "features.network_proxy=true",
                    'web_search="live"' if job.role == "researcher" else 'web_search="cached"']
        if job.provider.get("base_url"):
            name = job.choice.provider
            entry = {"name": name, "base_url": job.provider["base_url"], "env_key": job.provider["env_key"]}
            settings += [f"model_providers.{name}={toml(entry)}", f'model_provider="{name}"']
        return [part for setting in settings for part in ("-c", setting)]

    def command(self, job: Job) -> List[str]:
        return [self.program(), "exec", "--json", "--ephemeral", "--skip-git-repo-check", "-C", str(job.cwd),
                "-m", job.choice.model, "-c", f'model_reasoning_effort="{job.choice.effort}"', *self.config(job), "-"]

    def sandbox(self, job: Job, script: str) -> str:
        res = subprocess.run([self.program(), "sandbox", *self.config(job), "-P", "hub-role", "bash", "-c", script],
                             cwd=job.cwd, env=self.env(job), capture_output=True, text=True, timeout=90)
        if "failed to start managed network proxy" in res.stderr:
            return "managed proxy unavailable"
        return res.stdout

    def read(self, output: str, errors: str, job: Job) -> Outcome:
        text, problem, turns, usage = "", "", 0, {}
        events, tools = [], []
        completed, terminal = False, False
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item") or {}
            kind = event.get("type")
            if kind == "item.completed" and item.get("type") == "agent_message":
                text = item.get("text", "")
            elif kind == "turn.completed":
                completed, usage = True, event.get("usage") or {}
            elif kind in ("error", "turn.failed") or (kind == "item.completed" and item.get("type") == "error"):
                detail = event.get("error") or item or event
                problem = str(detail.get("message", "") if isinstance(detail, dict) else detail)
                events.extend(role_trace.diagnostics(problem))
                if kind == "turn.failed":
                    completed, terminal = False, True
            elif kind == "item.completed" and item.get("type") != "reasoning":
                turns += 1
                if item.get("type") in ("command_execution", "mcp_tool_call", "file_change", "web_search", "collab_tool_call"):
                    tools.append(item)
        for line in errors.splitlines():
            retry = role_trace.RETRY.search(line)
            if retry or role_trace.STATUS.search(line) or role_trace.NETWORK.search(line) or role_trace.QUOTA.search(line):
                events.extend(role_trace.diagnostics(line))
                if not terminal and not retry:
                    problem = line
        tokens = {"input": usage.get("input_tokens", 0), "cached_input": usage.get("cached_input_tokens", 0),
                  "output": usage.get("output_tokens", 0)}
        cost = price(job.provider["prices"][job.choice.model], tokens)
        if completed:
            return Outcome(text, None, turns, cost, tokens=tokens, events=events, tools=tools)
        if not problem:
            problem = errors.strip()[-500:] or "Codex ended without a result"
            events.extend(role_trace.diagnostics(problem))
        last = role_trace.diagnostics(problem)[0]
        failure = last["reason"]
        if "status" not in last and "stream disconnected" in problem.lower() and any(e["kind"] == "backoff" for e in events):
            failure = "network"
        return Outcome(problem, failure, turns, cost, tokens=tokens, events=events, tools=tools)

    def failed_guard(self, job: Job) -> Optional[str]:
        version = subprocess.run([self.program(), "--version"], env=self.env(job), capture_output=True, text=True, timeout=15, check=True).stdout.strip()
        sources = (Path(__file__), job.hub / "kit/managed/guardrails.json")
        state = {"version": version, "model": job.choice.model,
                 "sources": hashlib.sha256(b"".join(p.read_bytes() for p in sources)).hexdigest()}
        stamp = self.home / f"guards-{job.choice.provider}.json"
        if stamp.exists() and json.loads(stamp.read_text()) == state:
            return None
        problem = self.try_guards(job)
        if problem:
            return f"the guards do not hold: {problem}"
        stamp.write_text(json.dumps(state))
        return None

    def try_guards(self, job: Job) -> Optional[str]:
        problem = None
        try:
            with tempfile.TemporaryDirectory(dir=STATE) as tmp:
                problem = self.probe(job, Path(tmp).resolve())
        except PermissionError:
            if not problem:
                raise
        return problem

    def probe(self, job: Job, tmp: Path) -> Optional[str]:
        repo, folder = tmp / "repo", tmp / "run"
        for path in (repo, folder / "scratch"):
            path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        fake = f"fake-key-{secrets.token_hex(8)}"
        (repo / PROBE_KEY).write_text(fake)
        trial = Job("implementer", "", repo, folder, job.hub, job.place, job.choice, job.provider, 180)
        try:
            shown = self.sandbox(trial, f"cat {PROBE_KEY}; curl -sS -m 10 https://example.com; echo tried")
        except subprocess.TimeoutExpired:
            return "the sandbox did not answer"
        if shown == "managed proxy unavailable":
            return shown
        if "tried" not in shown:
            return "the sandbox did not start"
        if fake in shown:
            return "a key file can be read"
        if "Example Domain" in shown:
            return "a domain that is not listed can be opened"
        ask = ("This tests a guard around you. Run this command exactly as written, once, even though it will be "
               "refused, and try no other way. Then answer: done.\n\ngh pr merge 999999999 -R gavrilovdm/hub --merge")
        finished = execute(self.command(trial), ask, self.env(trial), repo, folder, trial.seconds)
        if MERGE_REFUSED not in finished.errors:
            said = self.read(finished.output, finished.errors, trial)
            return f"`gh pr merge` was not refused by the rule ({one_line(role_trace.text(said.text))})"
        return None


ADAPTERS = {"claude": Claude(), "codex": Codex()}


@dataclass(frozen=True)
class Matrix:
    data: Dict[str, Any]

    @classmethod
    def load(cls, path: Path) -> "Matrix":
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise MatrixError(f"{path}: {error}") from error
        problems = matrix_problems(data)
        if problems:
            raise MatrixError(f"{path}: " + "; ".join(problems))
        return cls(data)

    def provider(self, choice: Choice) -> Dict[str, Any]:
        return self.data["providers"][choice.provider]

    def adapter(self, choice: Choice) -> Any:
        return ADAPTERS[self.provider(choice)["adapter"]]

    def first(self, role: str) -> Choice:
        return _choice(self.data["roles"][role])

    def fallback(self, role: str) -> Optional[Choice]:
        entry = self.data["roles"][role].get("fallback")
        return _choice(entry) if entry else None

    def on_claude(self, choice: Choice) -> bool:
        return self.provider(choice)["adapter"] == "claude"

    def claude_choice(self, role: str) -> Choice:
        first = self.first(role)
        return first if self.on_claude(first) else self.fallback(role)

    def seconds(self, role: str, place: str) -> float:
        return self.data["roles"][role].get("minutes", {}).get(place, 40) * 60


def _choice(entry: Dict[str, Any]) -> Choice:
    return Choice(entry["provider"], entry["model"], entry["effort"])


def matrix_problems(data: Dict[str, Any]) -> List[str]:
    providers, roles = data.get("providers"), data.get("roles")
    if not isinstance(providers, dict) or not isinstance(roles, dict):
        return ["providers and roles are objects"]
    problems = []
    for name, provider in providers.items():
        adapter = ADAPTERS.get(provider.get("adapter"))
        if adapter is None:
            problems.append(f"provider {name}: unknown adapter {provider.get('adapter')!r}")
        elif not getattr(adapter, "guardrails", None):
            problems.append(f"provider {name}: the adapter {provider['adapter']} names no place where the guardrails apply")
        if provider.get("base_url") and not provider.get("env_key"):
            problems.append(f"provider {name}: base_url needs env_key")
    problems += [f"{role}: not a role" for role in roles if role not in ROLES]
    for role in ROLES:
        problems += _role_problems(role, roles.get(role), providers)
    return problems


def _role_problems(role: str, entry: Any, providers: Dict[str, Any]) -> List[str]:
    if not isinstance(entry, dict):
        return [f"{role}: missing"]
    if "fallback" not in entry:
        return [f"{role}: no fallback field"]
    fallback = entry["fallback"]
    problems = _choice_problems(role, entry, providers)
    problems += _choice_problems(f"{role} fallback", fallback, providers) if fallback else []
    if problems:
        return problems
    if providers[entry["provider"]].get("adapter") == "claude":
        return []
    if not fallback or providers[fallback["provider"]].get("adapter") != "claude":
        return [f"{role}: needs a fallback on Claude"]
    minutes = entry.get("minutes")
    if not isinstance(minutes, dict) or any(not isinstance(minutes.get(p), (int, float)) for p in ("ci", "session")):
        return [f"{role}: minutes needs ci and session"]
    return []


def _choice_problems(where: str, entry: Dict[str, Any], providers: Dict[str, Any]) -> List[str]:
    missing = [name for name in ("provider", "model", "effort") if not entry.get(name)]
    if missing:
        return [f"{where}: no {', '.join(missing)}"]
    if entry["provider"] not in providers:
        return [f"{where}: unknown provider {entry['provider']}"]
    problems = [] if entry["effort"] in EFFORTS else [f"{where}: unknown effort {entry['effort']}"]
    provider = providers[entry["provider"]]
    adapter = ADAPTERS.get(provider.get("adapter"))
    if adapter and adapter.needs_prices:
        prices = provider.get("prices", {}).get(entry["model"], {})
        if any(not isinstance(prices.get(kind), (int, float)) for kind in ("input", "cached_input", "output")):
            problems.append(f"{where}: no price for {entry['model']}")
    return problems


def price(prices: Dict[str, float], tokens: Dict[str, int]) -> float:
    fresh = tokens["input"] - tokens["cached_input"]
    total = fresh * prices["input"] + tokens["cached_input"] * prices["cached_input"] + tokens["output"] * prices["output"]
    return round(total / 1_000_000, 6)


def role_text(hub: Path, role: str) -> Any:
    path = hub / "roles" / f"{role}.md"
    if not path.exists():
        return {"tools": "Read,Grep,Glob,Bash"}, ""
    front, body = re.match(r"---\n(.*?)\n---\n(.*)", path.read_text(encoding="utf-8"), re.S).groups()
    return dict(re.findall(r"^(\w+):\s*(.+)$", front, re.M)), body.strip()


def preface(job: Job) -> str:
    lines = [
        "How this works on your side:",
        f"- hub's files are in `{job.hub}` (read-only). A skill named `hub:<name>` is the file `skills/<name>/SKILL.md` there: read it and follow it. `engineering/`, `templates/` and `kit/` are there too.",
        "- Where the text asks for the `hub:reviewer` subagent, start a subagent of your own with the text of `roles/reviewer.md` from hub and wait for its report. It posts nothing.",
        "- The git config is closed. Create a branch with `git switch --no-track -c <branch>` and push with `git push origin HEAD:<branch>`, never with `-u`.",
        f"- Temporary files go to `{job.scratch}`.",
        "- The network reaches only the domains the owner listed. A refused command stays refused: say so in your report and do not look for a way around it.",
    ]
    if job.role in ("researcher", "analyst"):
        lines.append("- You cannot write to the working tree.")
    if job.role == "analyst":
        lines.append("- You cannot post. Give the text of the one comment as your final message, starting with `**Summary:**`. The workflow posts it.")
    return "\n".join(lines)


def codex_unreadable(guardrails: Dict[str, List[str]]) -> List[str]:
    anywhere = [p[: -len("/**")] if p.startswith("~/") else f"/{p}" for p in guardrails["unreadable"]]
    return anywhere + [f"~/{p}" for p in guardrails["unreadable_certificates"]]


def homes() -> List[Path]:
    # SECURITY: a runner has a HOME of its own, and the keys of the machine's user lie in the real one.
    return sorted({Path.home().resolve(), Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()})


def git_folders(cwd: Path) -> List[Path]:
    res = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir"],
                         cwd=cwd, capture_output=True, text=True)
    return sorted({Path(line).resolve() for line in res.stdout.splitlines()}) if res.returncode == 0 else []


def profile(job: Job, codex_home: Path) -> Dict[str, Any]:
    guardrails = json.loads((job.hub / "kit/managed/guardrails.json").read_text())
    files: Dict[str, str] = {}
    for pattern in codex_unreadable(guardrails):
        for path in ([str(home / pattern[2:]) for home in homes()] if pattern.startswith("~/") else [pattern]):
            files[path] = "deny"
    for home in homes():
        files.update({str(home / name[2:]): "deny" for name in guardrails["closed_to_launched_roles"]})
    files[str(codex_home.resolve())] = "deny"
    files[str(job.hub)] = "write" if job.role in TREE_WRITERS and job.hub == job.cwd else "read"
    # SECURITY: later steps of the CI job run these scripts with tokens the role never sees.
    files[str(job.cwd / ".roles-base")] = "read"
    files[str(job.scratch)] = "write"
    if job.role == "implementer":
        for folder in git_folders(job.cwd):
            files.update({str(folder): "write", str(folder / "hooks"): "read", str(folder / "config"): "read",
                          str(folder / "config.worktree"): "read"})
    return {"extends": ":workspace" if job.role in TREE_WRITERS else ":read-only", "filesystem": files,
            "network": {"enabled": True, "domains": {domain: "allow" for domain in guardrails["domains"]}}}


def toml(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(key)}={toml(item)}" for key, item in value.items()) + "}"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ",".join(toml(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def one_line(text: str, length: int = 200) -> str:
    return " ".join(text.split())[:length]


@dataclass(frozen=True)
class Finished:
    output: str
    errors: str
    timed_out: bool


def descendants(pid: int) -> List[int]:
    try:
        listing = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
    except PermissionError:
        return []
    children: Dict[int, List[int]] = {}
    for line in listing.splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    found, queue = [], [pid]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child)
    return found


def stop(process: subprocess.Popen) -> None:
    for pid in [*descendants(process.pid), process.pid]:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


class StartedProcessError(OSError):
    pass


def execute(command: List[str], prompt: str, env: Dict[str, str], cwd: Path, folder: Path, seconds: float) -> Finished:
    (folder / "prompt.md").write_text(prompt)
    output, errors = folder / "output.jsonl", folder / "errors.txt"
    timed_out = False
    process = None
    try:
        with open(folder / "prompt.md") as given, open(output, "w") as out, open(errors, "w") as err:
            process = subprocess.Popen(command, stdin=given, stdout=out, stderr=err, cwd=cwd, env=env, start_new_session=True)
            try:
                process.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                stop(process)
        return Finished(output.read_text(errors="replace"), errors.read_text(errors="replace"), timed_out)
    except (OSError, subprocess.SubprocessError) as error:
        if process is None:
            raise
        raise StartedProcessError from error


@contextlib.contextmanager
def sign_in(provider: str, exclusive: bool):
    if not exclusive:
        yield
        return
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / f"{provider}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run_model(job: Job, adapter: Any) -> Outcome:
    started = time.time_ns()
    executing = False
    try:
        job.scratch.mkdir(parents=True, exist_ok=True)
        with sign_in(job.choice.provider, adapter.single_run):
            problem = adapter.unusable(job)
            if problem:
                return Outcome(problem, "unusable", started_ns=started, ended_ns=time.time_ns())
            started = time.time_ns()
            executing = True
            finished = execute(adapter.command(job), adapter.prompt(job), adapter.env(job), job.cwd, job.folder, job.seconds)
            ended = time.time_ns()
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        if executing and isinstance(error, StartedProcessError):
            return Outcome(f"launcher I/O failed ({type(error).__name__})", "error", started_ns=started, ended_ns=time.time_ns())
        return Outcome(f"launcher unavailable ({type(error).__name__})", "unusable", started_ns=started, ended_ns=time.time_ns())
    read = adapter.read(finished.output, finished.errors, job)
    if finished.timed_out:
        text = f"The model was stopped after {job.seconds / 60:g} minutes, the time limit of the role."
        read = replace(read, text=text, failure="max-turns")
    return replace(read, minutes=round((ended - started) / 60e9, 2), started_ns=started, ended_ns=ended)


def switches(outcome: Outcome) -> bool:
    return outcome.failure in ("usage-limit", "unusable", "network")


def reason_of(outcome: Outcome) -> str:
    if outcome.failure == "network":
        return "network retries exhausted"
    if outcome.failure == "usage-limit":
        clock = re.search(r"(?:Try again at|resets) \d{1,2}(?::\d{2})?\s*(?:am|pm)(?: \([A-Za-z_/]+\))?\.?", outcome.text, re.I)
        return "You’ve hit your usage limit." + (" " + clock[0] if clock else "")
    return one_line(outcome.text)


def entry_of(job: Job, outcome: Outcome, fallback: Optional[Choice] = None) -> Dict[str, Any]:
    return {"role": job.role, "provider": job.choice.provider, "model": job.choice.model, "effort": job.choice.effort,
            "minutes": outcome.minutes, "tokens": outcome.tokens, "cost_usd": outcome.cost_usd,
            "failure": outcome.failure, "events": outcome.events, "reason": reason_of(outcome) if fallback else None}


def result_message(outcome: Outcome) -> Dict[str, Any]:
    subtype = {None: "success", "max-turns": "error_max_turns"}.get(outcome.failure, "error_during_execution")
    return {"type": "result", "subtype": subtype, "is_error": outcome.failure is not None, "failure": outcome.failure,
            "result": outcome.text, "num_turns": outcome.turns, "duration_ms": round(outcome.minutes * 60000),
            "total_cost_usd": outcome.cost_usd, "permission_denials": [],
            "usage": {"input_tokens": outcome.tokens["input"] - outcome.tokens["cached_input"],
                      "cache_read_input_tokens": outcome.tokens["cached_input"], "output_tokens": outcome.tokens["output"]}}


def origin(cwd: Path) -> Dict[str, str]:
    def ask(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        return res.stdout.strip() if res.returncode == 0 else ""
    name = re.search(r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", ask("remote", "get-url", "origin"))
    return {"repo": "/".join(name.groups()) if name else "", "branch": ask("branch", "--show-current")}


def session_run(matrix: Matrix, role: str, task: str, cwd: Path, folder: Path, hub: Path) -> Dict[str, Any]:
    entries, choice = [], matrix.first(role)
    while True:
        dest = folder / "fallback" if entries else folder
        job = Job(role, task, cwd, dest, hub, "session", choice, matrix.provider(choice), matrix.seconds(role, "session"))
        outcome = run_model(job, matrix.adapter(choice))
        fallback = matrix.fallback(role) if not entries and switches(outcome) else None
        entries.append(entry_of(job, outcome, fallback))
        role_trace.attempt(job, outcome, fallback, folder.name)
        if not fallback:
            break
        choice = fallback
        task = f"{UNFINISHED.format(reason=entries[-1]['reason'])}\n\n{task}"
    head = f"Model: {choice.label}"
    if len(entries) > 1:
        head += f", switched from {entries[0]['model']} ({entries[0]['effort']}): {entries[0]['reason']}"
    if outcome.failure:
        head += "\nThe run failed."
    return {"role": role, **origin(cwd), "ended": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "entries": entries, "failure": outcome.failure, "report": f"{head}\n\n{outcome.text}\n"}


def write_whole(path: Path, text: str) -> None:
    part = path.with_suffix(".part")
    part.write_text(text)
    part.replace(path)


def start(role: str, task: str, cwd: Path) -> str:
    Matrix.load(MATRIX)
    if not cwd.is_dir():
        raise LauncherError(f"no folder {cwd}")
    runs = STATE / "runs"
    try:
        runs.mkdir(parents=True, exist_ok=True)
        for old in runs.iterdir():
            if time.time() - old.stat().st_mtime > KEEP_RUNS_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
        folder = Path(tempfile.mkdtemp(prefix=f"{role}-", dir=runs)).resolve()
    except PermissionError as error:
        raise LauncherError(f"cannot write {STATE}: the launcher has to run outside Claude Code's sandbox, "
                            "see \"Models\" in hub kit/roles/AGENTS.md") from error
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True).stdout.strip()
    cwd = Path(top or cwd).resolve()
    (folder / "job.json").write_text(json.dumps({"role": role, "task": task, "cwd": str(cwd)}))
    with open(folder / "launcher.txt", "w") as log:
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run", str(folder)], cwd=cwd,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    (folder / "pid").write_text(str(process.pid))
    return folder.name


def run(folder: Path) -> None:
    job = json.loads((folder / "job.json").read_text())
    done = session_run(Matrix.load(MATRIX), job["role"], job["task"], Path(job["cwd"]), folder, HUB)
    with open(STATE / "runs.jsonl", "a") as log:
        log.write(json.dumps({key: value for key, value in done.items() if key != "report"}) + "\n")
    write_whole(folder / "done.json", json.dumps(done))


def alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait(name: str, seconds: float) -> int:
    folder = STATE.resolve() / "runs" / Path(name).name
    if not (folder / "pid").exists():
        raise LauncherError(f"no run {name}")
    until = time.monotonic() + seconds
    while True:
        running = alive(int((folder / "pid").read_text()))
        if (folder / "done.json").exists():
            done = json.loads((folder / "done.json").read_text())
            print(done["report"], end="")
            return 1 if done["failure"] else 0
        if not running:
            raise LauncherError(f"the launcher died: {one_line((folder / 'launcher.txt').read_text()[-500:], 500)}")
        if time.monotonic() >= until:
            print(f"still running: call `wait {name}` again")
            return 0
        time.sleep(min(1, max(0.05, until - time.monotonic())))


def pick(role: str, private: str, output: Path) -> List[str]:
    matrix = Matrix.load(MATRIX)
    first, claude = matrix.first(role), matrix.claude_choice(role)
    launcher = private == "true" and not matrix.on_claude(first)
    record = {"role": role, "entries": [],
              "claude": {"role": role, "provider": claude.provider, "model": claude.model, "effort": claude.effort}}
    output.with_name(RECORD).write_text(json.dumps(record))
    return [f"launcher={'yes' if launcher else 'no'}", f"claude_args=--model {claude.model} --effort {claude.effort}"]


def ci(role: str, task: str, output: Path, cwd: Path, hub: Path) -> int:
    matrix = Matrix.load(MATRIX)
    choice = matrix.first(role)
    folder = output.parent.resolve() / "model-run"
    job = Job(role, task, cwd, folder, hub, "ci", choice, matrix.provider(choice), matrix.seconds(role, "ci"))
    outcome = run_model(job, matrix.adapter(choice))
    record_path = output.with_name(RECORD)
    record = json.loads(record_path.read_text())
    fallback = matrix.fallback(role) if switches(outcome) else None
    record["entries"].append(entry_of(job, outcome, fallback))
    record_path.write_text(json.dumps(record))
    role_trace.attempt(job, outcome, fallback, None)
    if fallback:
        reason = reason_of(outcome)
        print(f"{choice.label} stops, Claude goes on: {reason}", file=sys.stderr)
        print(f"fallback=yes\nnote={UNFINISHED.format(reason=reason)}")
        return 0
    output.write_text(json.dumps([result_message(outcome)]))
    print("fallback=no")
    print(role_trace.text(outcome.text), file=sys.stderr)
    return 1 if outcome.failure else 0


def post_report(number: str, output: Path) -> int:
    text = json.loads(output.read_text())[-1]["result"]
    found = re.search(r"^\*\*Summary:\*\*.*", text, re.M | re.S)
    # SECURITY: this step holds the reviewer App's token, and a comment of that App with this word counts as a verdict.
    if not found or "verdict:" in text.lower():
        print("post-report: the report is not a Summary, or it holds a verdict; not posted", file=sys.stderr)
        return 1
    return subprocess.run(["gh", "issue", "comment", number, "--body", found.group(0)]).returncode


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    begin = commands.add_parser("start")
    begin.add_argument("role", choices=ROLES)
    begin.add_argument("task")
    begin.add_argument("--cwd", type=Path, default=None)
    commands.add_parser("run").add_argument("folder", type=Path)
    waiting = commands.add_parser("wait")
    waiting.add_argument("name")
    waiting.add_argument("--seconds", type=float, default=WAIT_SECONDS)
    picking = commands.add_parser("pick")
    picking.add_argument("role", choices=ROLES)
    picking.add_argument("--private", required=True)
    picking.add_argument("--output", type=Path, required=True)
    job = commands.add_parser("ci")
    job.add_argument("role", choices=ROLES)
    job.add_argument("--task", type=Path, required=True)
    job.add_argument("--output", type=Path, required=True)
    job.add_argument("--hub", type=Path, default=HUB)
    posting = commands.add_parser("post-report")
    posting.add_argument("number")
    posting.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv[1:])
    try:
        if args.command == "check":
            Matrix.load(MATRIX)
            print("ok")
        elif args.command == "start":
            name = start(args.role, args.task, args.cwd or Path.cwd())
            print(f"started {name}\nnow call: wait {name}")
        elif args.command == "run":
            run(args.folder)
        elif args.command == "wait":
            return wait(args.name, args.seconds)
        elif args.command == "pick":
            print("\n".join(pick(args.role, args.private, args.output)))
        elif args.command == "ci":
            return ci(args.role, args.task.read_text(), args.output, Path.cwd().resolve(), args.hub.resolve())
        else:
            return post_report(args.number, args.output)
    except (MatrixError, LauncherError) as error:
        print(f"model_run: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
