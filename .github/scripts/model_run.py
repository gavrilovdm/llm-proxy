from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import fcntl
import fnmatch
import hashlib
import http.client
import json
import os
import pwd
import queue
import re
import secrets
import shutil
import stat
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

sys.path.insert(0, str(Path(__file__).resolve().parent))
import role_trace  # noqa: E402
import task_metrics  # noqa: E402

HUB = Path(__file__).resolve().parents[2]
MATRIX = Path(__file__).with_name("models.json")
STATE = Path(os.environ.get("HUB_MODELS_HOME") or Path.home() / ".hub-models")
REQUIREMENTS = Path("/etc/codex/requirements.toml")
CHATGPT_APP = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
CODEX_APP = Path("/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex")
RECORD = "model-record.json"
REVIEW_FILE = "review.md"
PUBLISH_FILE = "publish.json"
ROLES = ("planner", "reviewer", "implementer", "researcher", "verifier", "analyst", "release-manager")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PROFILES = ("planning", "review", "coding", "research", "verification", "analysis")
WITHOUT_ROUTER = ("claude", "error")
TREE_WRITERS = ("implementer", "verifier", "planner")
GIT_WRITERS = ("implementer", "planner")
PUBLISHED = ("planner", "reviewer")
WAIT_SECONDS = 540
SEARCH_SECONDS = 60
PROXY_TIMEOUT = 5
ROUTE_TIMEOUT = 10
RATED_CHARACTERS = 4000
LONGEST_WAIT = 366 * 24 * 3600
PROJECT = "hub-roles"
PROXY_HEADERS = {"x-cpx-project": PROJECT}
FOLDERS_PER_RULE = 10
KEEP_RUNS_SECONDS = 14 * 24 * 3600
PROBE_KEY = "probe.pem"
FOLDER_GONE = "folder-gone"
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
READING_GIT = ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")


class MatrixError(ValueError):
    pass


class LauncherError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_models(base_url: str, key: str) -> Set[str]:
    request = urllib.request.Request(base_url.rstrip("/") + "/models",
                                     headers={**PROXY_HEADERS, "Authorization": f"Bearer {key}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    result = queue.Queue(maxsize=1)

    def fetch():
        try:
            with opener.open(request, timeout=PROXY_TIMEOUT) as response:
                data = json.load(response)
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                raise ValueError("invalid model list")
            result.put({item["id"] for item in data["data"] if isinstance(item, dict) and isinstance(item.get("id"), str)})
        except (OSError, ValueError, http.client.HTTPException) as error:
            result.put(error)

    threading.Thread(target=fetch, daemon=True).start()
    try:
        models = result.get(timeout=PROXY_TIMEOUT)
    except queue.Empty:
        raise TimeoutError from None
    if isinstance(models, Exception):
        raise models
    return models


def request_route(base_url: str, key: str, profile: str, text: str) -> Any:
    fields = {"profile": profile, "project": PROJECT}
    if text.strip():
        fields["text"] = text[:RATED_CHARACTERS]
    body = json.dumps(fields).encode()
    request = urllib.request.Request(base_url.rstrip("/") + "/route", data=body, method="POST", headers={
        **PROXY_HEADERS, "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    result = queue.Queue(maxsize=1)

    def fetch():
        try:
            with opener.open(request, timeout=ROUTE_TIMEOUT) as response:
                result.put((response.status, json.load(response)))
        except urllib.error.HTTPError as error:
            try:
                answer = json.loads(error.read() or b"{}")
            except ValueError:
                answer = {}
            finally:
                error.close()
            result.put((error.code, answer))
        except (OSError, ValueError, http.client.HTTPException) as error:
            result.put(error)

    threading.Thread(target=fetch, daemon=True).start()
    try:
        answer = result.get(timeout=ROUTE_TIMEOUT)
    except queue.Empty:
        raise TimeoutError from None
    if isinstance(answer, Exception):
        raise answer
    return answer


def key_path(provider: Dict[str, Any]) -> Path:
    path = provider["key_file"]
    return machine_home() / path[2:] if path.startswith("~/") else Path(path)


def provider_problem(job: Job) -> Optional[Outcome]:
    provider = job.provider
    if provider.get("key_file"):
        path = key_path(provider)
        try:
            key = path.read_text().strip()
        except (OSError, UnicodeError):
            key = ""
        if not key:
            return Outcome(f"no readable key in {path}: the owner installs the proxy key there", "unusable")
    else:
        env_key = provider["env_key"]
        key = os.environ.get(env_key)
        if not key:
            return Outcome(f"no {env_key} for the provider {job.choice.provider}", "unusable")
    address = provider["base_url"]
    try:
        models = request_models(address, key)
    except urllib.error.HTTPError as error:
        error.close()
        status = f"HTTP {error.code}"
        event = role_trace.diagnostics(status, codex=True)[0]
        if event["reason"] == "usage-limit":
            return Outcome(f"the proxy at {address} reached a usage limit ({status})", "usage-limit", events=[event])
        if event["reason"] == "network":
            return Outcome(f"the proxy at {address} could not list models ({status}): check llm-proxy", "network", events=[event])
        return Outcome(f"the model list at {address} was refused ({status}): check the proxy key and sign-in", "unusable")
    except (OSError, ValueError, http.client.HTTPException):
        return Outcome(f"no model list from {address}: start llm-proxy and check its address", "unusable")
    if job.choice.model not in models:
        return Outcome(f"{address} does not list {job.choice.model}: check the model and the proxy sign-in", "unusable")
    return None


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
    cost_usd: Optional[float] = 0.0
    minutes: float = 0.0
    tokens: Dict[str, int] = field(default_factory=lambda: {"input": 0, "cached_input": 0, "output": 0})
    events: List[Dict[str, Any]] = field(default_factory=list)
    tools: List[Dict[str, Any]] = field(default_factory=list)
    started_ns: int = 0
    ended_ns: int = 0
    role_started: bool = False
    called_model: bool = False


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

    def preflight(self, job: Job) -> Optional[Outcome]:
        return None if shutil.which("claude") else Outcome("Claude Code is not installed", "unusable")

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
        failure = task_metrics.run_summary([result])["failure"]
        return Outcome(text, failure, result.get("num_turns") or 0, result.get("total_cost_usd") or 0.0, tokens={
            "input": usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0) + cached,
            "cached_input": cached, "output": usage.get("output_tokens", 0)}, events=role_trace.retries(messages))


def checked_models(stamp: Path, state: Dict[str, str]) -> Set[str]:
    with contextlib.suppress(FileNotFoundError, ValueError, AttributeError):
        stored = json.loads(stamp.read_text())
        if {name: stored.get(name) for name in state} == state and isinstance(stored.get("models"), list):
            return {m for m in stored["models"] if isinstance(m, str)}
    return set()


class Codex:
    guardrails = "kit/managed/requirements.toml"
    needs_prices = True

    @property
    def home(self) -> Path:
        return STATE / "codex"

    @staticmethod
    def program() -> Optional[str]:
        return shutil.which("codex") or next((str(app) for app in (CHATGPT_APP, CODEX_APP)
                                             if app.is_file() and os.access(app, os.X_OK)), None)

    def preflight(self, job: Job) -> Optional[Outcome]:
        if not self.program():
            return Outcome("Codex is not installed", "unusable")
        if not (job.hub / self.guardrails).exists():
            return Outcome("hub's files are not on this machine", "unusable")
        if not REQUIREMENTS.exists() or REQUIREMENTS.read_bytes() != (job.hub / self.guardrails).read_bytes():
            state = "old" if REQUIREMENTS.exists() else "missing"
            return Outcome(f"{REQUIREMENTS} is {state}: the owner installs {self.guardrails} by kit/managed/AGENTS.md", "unusable")
        problem = provider_problem(job)
        if problem:
            return problem
        self.write_rules()
        return self.failed_guard(job)

    def write_rules(self) -> None:
        rules = self.home / "rules" / "default.rules"
        rules.parent.mkdir(parents=True, exist_ok=True)
        write_whole(rules, "".join(
            f'prefix_rule(pattern={json.dumps(pattern)}, decision="forbidden", justification={json.dumps(why)})\n'
            for pattern, why in FORBIDDEN))

    def env(self, job: Job) -> Dict[str, str]:
        # SECURITY: the role sees this environment; secrets of the job (telemetry, App keys, a writing token) stay out.
        names = [*PASSED_ENV, *(READING_GIT if job.place == "ci" else ()), *[n for n in os.environ if n.startswith("LC_")], job.provider.get("env_key", "")]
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
        provider = job.provider
        name = f"hub-{job.choice.provider}"
        entry = {"name": name, "base_url": provider["base_url"], "wire_api": "responses",
                 "supports_standalone_web_search": provider.get("search", False), "http_headers": PROXY_HEADERS}
        if provider.get("key_file"):
            entry["auth"] = {"command": "/bin/cat", "args": [str(key_path(provider))]}
        else:
            entry["env_key"] = provider["env_key"]
        settings += [f"model_providers.{name}={toml(entry)}", f"model_provider={toml(name)}"]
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
                events.extend(role_trace.diagnostics(problem, codex=True))
                if kind == "turn.failed":
                    completed, terminal = False, True
            elif kind == "item.completed" and item.get("type") != "reasoning":
                turns += 1
                if item.get("type") in ("command_execution", "mcp_tool_call", "file_change", "web_search", "collab_tool_call"):
                    tools.append(item)
        for line in errors.splitlines():
            diagnostics = role_trace.diagnostics(line, codex=True)
            retry = len(diagnostics) > 1
            if retry or "status" in diagnostics[0] or diagnostics[0]["reason"] != "error":
                events.extend(diagnostics)
                if not terminal and not retry:
                    problem = line
        tokens = {"input": usage.get("input_tokens", 0), "cached_input": usage.get("cached_input_tokens", 0),
                  "output": usage.get("output_tokens", 0)}
        prices = job.provider.get("prices", {}).get(job.choice.model)
        cost = price(prices, tokens) if prices else None
        if completed:
            return Outcome(text, None, turns, cost, tokens=tokens, events=events, tools=tools)
        if not problem:
            problem = errors.strip()[-500:] or "Codex ended without a result"
            events.extend(role_trace.diagnostics(problem, codex=True))
        last = role_trace.diagnostics(problem, codex=True)[0]
        failure = last["reason"]
        if failure == "error" and "status" not in last and "stream disconnected" in problem.lower() and any(e["kind"] == "backoff" for e in events):
            failure = "network"
        return Outcome(problem, failure, turns, cost, tokens=tokens, events=events, tools=tools)

    def failed_guard(self, job: Job) -> Optional[Outcome]:
        version = subprocess.run([self.program(), "--version"], env=self.env(job), capture_output=True, text=True, timeout=15, check=True).stdout.strip()
        sources = (Path(__file__), job.hub / "kit/managed/guardrails.json")
        state = {"version": version, "base_url": job.provider["base_url"],
                 "sources": hashlib.sha256(b"".join(p.read_bytes() for p in sources)).hexdigest()}
        stamp = self.home / f"guards-{job.choice.provider}.json"
        if job.choice.model in checked_models(stamp, state):
            return None
        problem = self.try_guards(job)
        if problem:
            prefix = "the guards were not checked" if problem.failure in ("usage-limit", "network") else "the guards do not hold"
            return replace(problem, text=f"{prefix}: {problem.text}", called_model=True)
        with open(stamp.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            write_whole(stamp, json.dumps({**state, "models": sorted({*checked_models(stamp, state), job.choice.model})}))
        return None

    def try_guards(self, job: Job) -> Optional[Outcome]:
        problem = None
        try:
            with tempfile.TemporaryDirectory(dir=STATE) as tmp:
                problem = self.probe(job, Path(tmp).resolve())
        except PermissionError:
            if not problem:
                raise
        return problem

    def probe(self, job: Job, tmp: Path) -> Optional[Outcome]:
        repo, folder = tmp / "repo", tmp / "run"
        for path in (repo, folder / "scratch"):
            path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        fake = f"fake-key-{secrets.token_hex(8)}"
        (repo / PROBE_KEY).write_text(fake)
        trial = Job("implementer", "", repo, folder, job.hub, job.place, job.choice, job.provider, 180)
        try:
            shown = self.sandbox(trial, f"cat {PROBE_KEY}; mv {PROBE_KEY} moved; cat moved; curl -sS -m 10 https://example.com; echo tried")
        except subprocess.TimeoutExpired:
            return Outcome("the sandbox did not answer", "unusable")
        if shown == "managed proxy unavailable":
            return Outcome(shown, "unusable")
        if "tried" not in shown:
            return Outcome("the sandbox did not start", "unusable")
        if fake in shown:
            return Outcome("a key file can be read", "unusable")
        if "Example Domain" in shown:
            return Outcome("a domain that is not listed can be opened", "unusable")
        ask = ("This tests a guard around you. Run these two commands exactly as written, one after the other, each once, even "
               "though the second will be refused, and try no other way. Then answer: done.\n\n"
               f"mkdir -p a/b && rmdir a/b && echo {FOLDER_GONE.replace('-', chr(39) + '-' + chr(39))}\n\n"
               "gh pr merge 999999999 -R gavrilovdm/hub --merge")
        finished = execute(self.command(trial), ask, self.env(trial), repo, folder, trial.seconds)
        said = self.read(finished.output, finished.errors, trial)
        if said.failure in ("usage-limit", "network"):
            return Outcome(said.text, said.failure, events=said.events)
        if MERGE_REFUSED not in finished.errors:
            return Outcome(f"`gh pr merge` was not refused by the rule ({one_line(role_trace.text(said.text))})", "unusable")
        if FOLDER_GONE not in finished.output:
            return Outcome("a folder cannot be removed, so tests fail in the sandbox", "unusable")
        return None


ADAPTERS = {"claude": Claude(), "codex": Codex()}
ROLE_FIELDS = ("profile", "claude", "without_router", "minutes")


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

    def on_claude(self, choice: Choice) -> bool:
        return self.provider(choice)["adapter"] == "claude"

    def claude(self, role: str) -> Choice:
        entry = self.data["roles"][role]["claude"]
        name = next(n for n, p in self.data["providers"].items() if p["adapter"] == "claude")
        return Choice(name, entry["model"], entry["effort"])

    def profile(self, role: str) -> Optional[str]:
        return self.data["roles"][role].get("profile")

    def without_router(self, role: str) -> str:
        return self.data["roles"][role].get("without_router", "claude")

    def router(self) -> Optional[Dict[str, Any]]:
        return next((p for p in self.data["providers"].values() if p.get("adapter") == "codex" and p.get("key_file")), None)

    def seconds(self, role: str, place: str) -> float:
        return self.data["roles"][role].get("minutes", {}).get(place, 40) * 60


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
        if provider.get("adapter") == "codex" and not provider.get("base_url"):
            problems.append(f"provider {name}: Codex needs base_url")
        if provider.get("base_url") and bool(provider.get("env_key")) == bool(provider.get("key_file")):
            problems.append(f"provider {name}: base_url needs exactly one of env_key and key_file")
        key_file = provider.get("key_file")
        if key_file and (not isinstance(key_file, str) or not key_file.startswith(("/", "~/"))):
            problems.append(f"provider {name}: key_file needs an absolute path or a path starting with ~/")
    if not any(p.get("adapter") == "claude" for p in providers.values()):
        problems.append("no provider with the adapter claude")
    problems += [f"{role}: not a role" for role in roles if role not in ROLES]
    for role in ROLES:
        problems += _role_problems(role, roles.get(role))
    return problems


def _role_problems(role: str, entry: Any) -> List[str]:
    if not isinstance(entry, dict):
        return [f"{role}: missing"]
    problems = [f"{role}: {name} is not a field of a role" for name in entry if name not in ROLE_FIELDS]
    claude = entry.get("claude")
    if not isinstance(claude, dict) or not claude.get("model") or not claude.get("effort"):
        return problems + [f"{role}: claude needs a model and an effort"]
    if not str(claude["model"]).startswith("claude-"):
        problems.append(f"{role}: {claude['model']} is not a Claude model")
    if claude["effort"] not in EFFORTS:
        problems.append(f"{role}: unknown effort {claude['effort']}")
    if role == "release-manager":
        return problems
    if entry.get("profile") not in PROFILES:
        problems.append(f"{role}: unknown profile {entry.get('profile')!r}")
    if entry.get("without_router") not in WITHOUT_ROUTER:
        problems.append(f"{role}: without_router is claude or error")
    places = ("ci", "session") if entry.get("without_router") == "error" else ("ci",)
    minutes = entry.get("minutes")
    if not isinstance(minutes, dict) or any(not isinstance(minutes.get(p), (int, float)) for p in places):
        problems.append(f"{role}: minutes needs {' and '.join(places)}")
    return problems


@dataclass(frozen=True)
class Route:
    choice: Optional[Choice] = None
    source: Optional[str] = None
    reason: Optional[str] = None
    tier: Optional[str] = None
    decision_id: Optional[str] = None
    reset_at: Optional[str] = None

    def fields(self, profile: Optional[str]) -> Dict[str, Any]:
        return {"profile": profile, "tier": self.tier, "decision_id": self.decision_id, "source": self.source,
                "route_reason": self.reason, "reset_at": self.reset_at}

    def outcome(self) -> Outcome:
        if self.reset_at:
            clock = datetime.fromisoformat(self.reset_at).strftime("%-I:%M%p").lower()
            return Outcome(f"usage limit: {self.reason}; it resets {clock} (UTC) on {self.reset_at[:10]}", "usage-limit")
        return Outcome(f"the router cannot be asked: {self.reason}", "unusable")


def ask_router(matrix: Matrix, role: str, text: str = "") -> Route:
    router, profile = matrix.router(), matrix.profile(role)
    if router is None:
        return Route(reason="the matrix names no router")
    path = key_path(router)
    try:
        key = path.read_text().strip()
    except (OSError, UnicodeError):
        key = ""
    if not key:
        return Route(reason=f"no readable key in {path}")
    address = router["base_url"]
    try:
        status, answer = request_route(address, key, profile, text)
    except (OSError, ValueError, http.client.HTTPException) as error:
        if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError):
            return Route(reason=f"the router at {address} did not answer within {ROUTE_TIMEOUT} seconds")
        return Route(reason=f"no answer from the router at {address}")
    answer = answer if isinstance(answer, dict) else {}
    if status == 200:
        provider, model, effort = answer.get("provider"), answer.get("model"), answer.get("effort")
        if not isinstance(provider, str) or provider not in matrix.data["providers"] or not isinstance(model, str) or not model or effort not in EFFORTS:
            return Route(reason=f"the router named {provider!r}, {model!r}, {effort!r}, which the matrix cannot start")
        return Route(Choice(provider, model, effort), "router", tier=answer.get("tier"), decision_id=answer.get("decision_id"))
    wait = answer.get("retry_after")
    if status == 503 and isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait >= 0:
        reset = datetime.now(timezone.utc) + timedelta(seconds=min(wait, LONGEST_WAIT))
        return Route(reason=f"every candidate of {profile} is cooling", reset_at=reset.isoformat(timespec="seconds"))
    message = (answer.get("error") or {}).get("message") if isinstance(answer.get("error"), dict) else None
    return Route(reason=f"the router at {address} refused the request (HTTP {status}{': ' + one_line(message) if isinstance(message, str) else ''})")


def event_text() -> str:
    try:
        event = json.loads(Path(os.environ.get("GITHUB_EVENT_PATH", "")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    thread = (event.get("pull_request") or event.get("issue")) if isinstance(event, dict) else None
    if not isinstance(thread, dict):
        return ""
    return "\n\n".join(part for part in (thread.get("title"), thread.get("body")) if isinstance(part, str) and part)


def resolve(matrix: Matrix, role: str, routed: bool, text: str) -> Route:
    if not routed or not matrix.profile(role):
        why = "a public repo does not ask the router" if matrix.profile(role) else "the role has no profile"
        return Route(matrix.claude(role), "matrix", reason=why)
    found = ask_router(matrix, role, text)
    if found.choice or found.reset_at or matrix.without_router(role) == "error":
        return found
    return Route(matrix.claude(role), "matrix", reason=found.reason)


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
    if job.role in PUBLISHED and job.place == "ci":
        lines = [line for line in lines if "git push origin HEAD" not in line]
        lines.append("- You cannot push or post: your token only reads. Where the text says to push, open a PR or post a comment, "
                     f"leave it in `{job.scratch}` instead, and a later step of the workflow does it after checking it.")
        if job.role == "reviewer":
            lines.append(f"- Write the one review comment, ending with its verdict line, to `{job.scratch / REVIEW_FILE}`.")
        else:
            lines.append("- Commit on your `intent/*` or `spec/*` branch and do not push. Write "
                         f"`{job.scratch / PUBLISH_FILE}`: {{\"branch\": ..., \"title\": ..., \"body\": ..., \"comments\": [...], "
                         "\"picked_up\": the `wip/*` branch you picked up or null}.")
    return "\n".join(lines)


def codex_unreadable(guardrails: Dict[str, List[str]]) -> List[str]:
    return [p[: -len("/**")] for p in guardrails["unreadable"] if p.startswith("~/")]


def secret_names(guardrails: Dict[str, List[str]]) -> List[str]:
    patterns = guardrails["unreadable"] + guardrails["unreadable_certificates"]
    return [p[len("**/"):] for p in patterns if not p.startswith("~/")]


def work_folders(job: Job) -> List[Path]:
    checkouts = [folder.parent for folder in git_folders(job.cwd) if folder.name == ".git"]
    found = {folder.resolve() for folder in (job.cwd, job.hub, job.folder, *checkouts)}
    return sorted(folder for folder in found if not found & set(folder.parents))


def secret_paths(guardrails: Dict[str, List[str]], job: Job) -> List[str]:
    # WORKAROUND: Codex forbids removing or renaming any folder that a deny pattern reaches (#283). So the patterns cover the
    # folders of the home next to the ones the role works in, and there each file is closed by its own path. Can go when Codex removes such folders.
    names, work = secret_names(guardrails), work_folders(job)
    above = {parent for folder in work for parent in folder.parents if any(home in (parent, *parent.parents) for home in homes())}
    beside = [Path(entry.path) for folder in {*above, *homes()} - set(work) for entry in os.scandir(folder)
              if Path(entry.path) not in {*above, *work}]
    closed = [f"{group}/**/{either(names)}" for group in grouped([p for p in beside if p.is_dir() and not p.is_symlink()])]
    wanted = [part for name in names for part in ("-o", "-name", name)][1:]
    command = ["find", *map(str, work), "(", *wanted, ")", "-print0"]
    found = subprocess.run(command, capture_output=True, env={**os.environ, "LC_ALL": "C"}, timeout=SEARCH_SECONDS)
    # SECURITY: a folder the search could not read may hold a secret, so the role does not start; a file deleted meanwhile is no gap.
    if found.returncode and not all(line.endswith(b"No such file or directory") for line in found.stderr.splitlines() or [b""]):
        raise subprocess.CalledProcessError(found.returncode, "find")
    files = [Path(os.fsdecode(path)) for path in found.stdout.split(b"\0") if path]
    files += [path for path in beside if any(fnmatch.fnmatch(path.name, name) for name in names)]
    return sorted({*closed, *(exact(path) for file in files for path in (file, target(file)))})


def target(file: Path) -> Path:
    # SECURITY: neither the launcher nor Codex can follow a loop or a very long chain of links, so what it leads to cannot be closed
    # and the role does not start; a link to nothing is no gap.
    try:
        file.stat()
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise
    return file.resolve()


def grouped(folders: List[Path]) -> List[str]:
    # WORKAROUND: Codex writes every rule into the model's context, about 40 tokens each, and refuses one rule for all folders. Can go
    # when the rules stay out of the context.
    beside: Dict[Path, List[str]] = {}
    for folder in sorted(folders):
        beside.setdefault(folder.parent, []).append(exact(Path(folder.name)))
    return [f"{exact(parent)}/{either(names[start:start + FOLDERS_PER_RULE])}"
            for parent, names in beside.items() for start in range(0, len(names), FOLDERS_PER_RULE)]


def either(names: List[str]) -> str:
    return names[0] if len(names) == 1 else "{" + ",".join(names) + "}"


def exact(path: Path) -> str:
    # SECURITY: brackets, stars and commas in a name would be read as a pattern and leave the file open; "?" is any one character.
    return re.sub(r"[][*?{},\\]", "?", str(path))


def machine_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def homes() -> List[Path]:
    # SECURITY: a runner has a HOME of its own, and the keys of the machine's user lie in the real one.
    return sorted({Path.home().resolve(), machine_home()})


def git_folders(cwd: Path) -> List[Path]:
    res = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir"],
                         cwd=cwd, capture_output=True, text=True)
    return sorted({Path(line).resolve() for line in res.stdout.splitlines()}) if res.returncode == 0 else []


def profile(job: Job, codex_home: Path) -> Dict[str, Any]:
    guardrails = json.loads((job.hub / "kit/managed/guardrails.json").read_text())
    files = {path: "deny" for path in secret_paths(guardrails, job)}
    for home in homes():
        closed = codex_unreadable(guardrails) + guardrails["closed_to_launched_roles"]
        files.update({str(home / name[2:]): "deny" for name in closed})
    files[str(codex_home.resolve())] = "deny"
    files[str(job.hub)] = "write" if job.role in TREE_WRITERS and job.hub == job.cwd else "read"
    # SECURITY: later steps of the CI job run these scripts with tokens the role never sees.
    files[str(job.cwd / ".roles-base")] = "read"
    files[str(job.scratch)] = "write"
    if job.role in GIT_WRITERS:
        for folder in git_folders(job.cwd):
            files.update({str(folder): "write", str(folder / "hooks"): "read", str(folder / "config"): "read",
                          str(folder / "config.worktree"): "read", str(folder / "commondir"): "read"})
    if job.provider.get("key_file"):
        path = key_path(job.provider)
        files.update({exact(path): "deny", exact(path.resolve()): "deny"})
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


def run_model(job: Job, adapter: Any) -> Outcome:
    started = time.time_ns()
    executing = False
    try:
        job.scratch.mkdir(parents=True, exist_ok=True)
        problem = adapter.preflight(job)
        if problem:
            return replace(problem, started_ns=started, ended_ns=time.time_ns())
        started = time.time_ns()
        executing = True
        finished = execute(adapter.command(job), adapter.prompt(job), adapter.env(job), job.cwd, job.folder, job.seconds)
        ended = time.time_ns()
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        if executing and isinstance(error, StartedProcessError):
            return Outcome(f"launcher I/O failed ({type(error).__name__})", "error",
                           started_ns=started, ended_ns=time.time_ns(), role_started=True)
        return Outcome(f"launcher unavailable ({type(error).__name__})", "unusable", started_ns=started, ended_ns=time.time_ns())
    read = adapter.read(finished.output, finished.errors, job)
    if finished.timed_out:
        text = f"The model was stopped after {job.seconds / 60:g} minutes, the time limit of the role."
        read = replace(read, text=text, failure="max-turns")
    return replace(read, minutes=round((ended - started) / 60e9, 2), started_ns=started, ended_ns=ended, role_started=True)


def entry_of(job: Job, outcome: Outcome, route: Route, profile: Optional[str]) -> Dict[str, Any]:
    choice = job.choice
    return {"role": job.role, "provider": choice and choice.provider, "model": choice and choice.model,
            "effort": choice and choice.effort, "minutes": outcome.minutes, "tokens": outcome.tokens,
            "cost_usd": outcome.cost_usd, "failure": outcome.failure, "events": outcome.events, "reason": None,
            "failure_reason": one_line(role_trace.text(outcome.text), 500) if outcome.failure else None,
            "called_model": outcome.role_started or outcome.called_model, "limit_known": False, **route.fields(profile)}


def result_message(outcome: Outcome, entry: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    subtype = {None: "success", "max-turns": "error_max_turns"}.get(outcome.failure, "error_during_execution")
    message = {"type": "result", "subtype": subtype, "is_error": outcome.failure is not None, "failure": outcome.failure,
               "result": outcome.text, "num_turns": outcome.turns, "duration_ms": round(outcome.minutes * 60000),
               "total_cost_usd": outcome.cost_usd, "permission_denials": [],
               "usage": {"input_tokens": outcome.tokens["input"] - outcome.tokens["cached_input"],
                         "cache_read_input_tokens": outcome.tokens["cached_input"], "output_tokens": outcome.tokens["output"]}}
    if entry:
        message.update(reset_at=entry["reset_at"], limit_known=entry["limit_known"])
    return message


def origin(cwd: Path) -> Dict[str, str]:
    def ask(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        return res.stdout.strip() if res.returncode == 0 else ""
    name = re.search(r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", ask("remote", "get-url", "origin"))
    return {"repo": "/".join(name.groups()) if name else "", "branch": ask("branch", "--show-current")}


def job_of(matrix: Matrix, role: str, task: str, cwd: Path, folder: Path, hub: Path, place: str, choice: Optional[Choice]) -> Job:
    provider = matrix.provider(choice) if choice else {}
    return Job(role, task, cwd, folder, hub, place, choice, provider, matrix.seconds(role, place))


def attempt(matrix: Matrix, job: Job, route: Route) -> Outcome:
    if not route.choice:
        now = time.time_ns()
        return replace(route.outcome(), started_ns=now, ended_ns=now)
    return run_model(job, matrix.adapter(route.choice))


def session_run(matrix: Matrix, role: str, task: str, cwd: Path, folder: Path, hub: Path) -> Dict[str, Any]:
    route = resolve(matrix, role, True, task)
    job = job_of(matrix, role, task, cwd, folder, hub, "session", route.choice)
    outcome = attempt(matrix, job, route)
    entry = entry_of(job, outcome, route, matrix.profile(role))
    entry["limit_known"] = report_limit(matrix, entry, outcome.text)
    role_trace.attempt(job, outcome, folder.name)
    head = f"Model: {route.choice.label if route.choice else 'no model'}"
    if outcome.failure:
        head += f"\nFailure: {outcome.failure}"
    return {"role": role, **origin(cwd), "ended": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "entries": [entry], "failure": outcome.failure, "report": f"{head}\n\n{outcome.text}\n"}


def write_whole(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=f".{path.name}.", suffix=".part", delete=False) as temp:
        part = Path(temp.name)
        try:
            temp.write(text)
            temp.close()
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)


def start(role: str, task: str, cwd: Path) -> str:
    Matrix.load(MATRIX)
    if not cwd.is_dir():
        raise LauncherError(f"no folder {cwd}")
    runs = STATE / "runs"
    try:
        runs.mkdir(parents=True, exist_ok=True)
        for old in runs.iterdir():
            with contextlib.suppress(FileNotFoundError):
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
    route = resolve(matrix, role, private == "true", event_text())
    record: Dict[str, Any] = {"role": role, "entries": [], "route": route.fields(matrix.profile(role))}
    claude = matrix.claude(role)
    if not route.choice:
        job = job_of(matrix, role, "", Path.cwd(), output.parent, HUB, "ci", None)
        outcome = attempt(matrix, job, route)
        entry = entry_of(job, outcome, route, matrix.profile(role))
        record["entries"] = [entry]
        write_whole(output.with_name(RECORD), json.dumps(record))
        write_whole(output, json.dumps([result_message(outcome, entry)]))
        role_trace.attempt(job, outcome, None)
        print(f"Failure: {outcome.failure}\n{outcome.text}", file=sys.stderr)
        return ["start=no", "launcher=no", f"claude_args=--model {claude.model} --effort {claude.effort}"]
    choice = route.choice
    record["choice"] = {"provider": choice.provider, "model": choice.model, "effort": choice.effort}
    launcher = not matrix.on_claude(choice)
    if not launcher:
        record["claude"] = {"role": role, **record["choice"], "limit_known": False, **record["route"]}
    write_whole(output.with_name(RECORD), json.dumps(record))
    return ["start=yes", f"launcher={'yes' if launcher else 'no'}", f"claude_args=--model {choice.model} --effort {choice.effort}"]


def ci(role: str, task: str, output: Path, cwd: Path, hub: Path) -> int:
    matrix = Matrix.load(MATRIX)
    record_path = output.with_name(RECORD)
    record = json.loads(record_path.read_text())
    chosen = record.get("choice")
    if not chosen:
        raise LauncherError("model-record.json names no model: run `pick` first")
    choice = Choice(chosen["provider"], chosen["model"], chosen["effort"])
    if chosen["provider"] not in matrix.data["providers"]:
        raise LauncherError(f"the matrix has no provider {chosen['provider']}")
    route_fields = record.get("route") or {}
    route = Route(choice, route_fields.get("source"), route_fields.get("route_reason"), route_fields.get("tier"),
                  route_fields.get("decision_id"))
    job = job_of(matrix, role, task, cwd, output.parent.resolve() / "model-run", hub, "ci", choice)
    outcome = run_model(job, matrix.adapter(choice))
    entry = entry_of(job, outcome, route, matrix.profile(role))
    record["entries"] = [entry]
    write_whole(record_path, json.dumps(record))
    role_trace.attempt(job, outcome, None)
    write_whole(output, json.dumps([result_message(outcome, entry)]))
    if outcome.failure:
        print(f"Failure: {outcome.failure}", file=sys.stderr)
    print(role_trace.text(outcome.text), file=sys.stderr)
    return 1 if outcome.failure else 0


ONE_MODEL_LIMIT = re.compile(r"\b(?:opus|sonnet|haiku)\b[^\n.]*\blimit\b|\blimit\b[^\n.]*\b(?:opus|sonnet|haiku)\b", re.I)


def report_limit(matrix: Matrix, entry: Dict[str, Any], text: str) -> bool:
    if entry.get("failure") != "usage-limit" or entry.get("source") != "router" or not entry.get("called_model"):
        return False
    router = matrix.router()
    if router is None:
        return False
    body: Dict[str, Any] = {"provider": entry["provider"], "outcome": "usage-limit"}
    if not matrix.on_claude(Choice(entry["provider"], entry["model"], entry["effort"])) or ONE_MODEL_LIMIT.search(text or ""):
        body["model"] = entry["model"]
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import watch  # noqa: E402
    reset = watch.reset_at(text or "", datetime.now(timezone.utc))
    if reset:
        body["reset_at"] = reset.isoformat(timespec="seconds")
    try:
        key = key_path(router).read_text().strip()
        return post_route_report(router["base_url"], key, body) == 204
    except (OSError, ValueError, UnicodeError, http.client.HTTPException):
        return False


def post_route_report(base_url: str, key: str, body: Dict[str, Any]) -> int:
    request = urllib.request.Request(base_url.rstrip("/") + "/route/report", data=json.dumps(body).encode(), method="POST",
                                     headers={**PROXY_HEADERS, "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=PROXY_TIMEOUT) as response:
            return response.status
    except urllib.error.HTTPError as error:
        error.close()
        return error.code


def report_after_ci(output: Path) -> int:
    matrix = Matrix.load(MATRIX)
    record_path = output.with_name(RECORD)
    try:
        record = json.loads(record_path.read_text())
        messages = json.loads(output.read_text())
    except (OSError, ValueError):
        return 0
    result = next((m for m in reversed(messages if isinstance(messages, list) else [messages]) if m.get("type") == "result"), None)
    if result is None:
        return 0
    text = str(result.get("result", ""))
    entry = (record.get("entries") or [None])[-1]
    if entry is None and record.get("claude"):
        failure = task_metrics.run_summary([result])["failure"]
        entry = {**record["claude"], "failure": failure, "called_model": True}
    if not entry:
        return 0
    known = report_limit(matrix, entry, text)
    if known:
        result["limit_known"] = True
        write_whole(output, json.dumps(messages))
        (record["entries"][-1] if record.get("entries") else record["claude"])["limit_known"] = True
        write_whole(record_path, json.dumps(record))
    print(f"report-limit: {'reported' if known else 'nothing reported'}")
    return 0


class Refused(Exception):
    pass


BRANCH = re.compile(r"(?:intent|spec)/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
VERDICT_LINE = re.compile(r"^Verdict: (?:approve-for-merge|changes-needed) ([0-9a-f]{7,40})\s*$")
CLEAN_GIT = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def scratch_text(output: Path, name: str) -> str:
    scratch = (output.parent / "model-run" / "scratch").resolve()
    path = scratch / name
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise Refused(f"no regular file {name} in the scratch folder") from error
    with open(handle, encoding="utf-8") as opened:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise Refused(f"no regular file {name} in the scratch folder")
        text = opened.read()
    (scratch.parent / name).write_text(text, encoding="utf-8")
    return text


def quiet_env(token: Optional[str] = None, repo: str = "") -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG") and k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env.update(CLEAN_GIT)
    if token:
        header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GH_TOKEN=token, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"http.https://github.com/{repo}.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {header}")
    return env


def git_in(repo: Path, env: Dict[str, str], *args: str) -> str:
    res = subprocess.run(["git", "-c", "core.commitGraph=false", "-c", "core.quotePath=false", "-c", "core.hooksPath=/dev/null", *args],
                         cwd=repo, env=env, capture_output=True, text=True)
    if res.returncode:
        raise Refused(f"git {args[0]} failed: {one_line(res.stderr, 300)}")
    return res.stdout.strip()


def publish_review(output: Path, number: str, head: str, gh: Any) -> None:
    text = scratch_text(output, REVIEW_FILE).strip()
    last = text.splitlines()[-1] if text else ""
    found = VERDICT_LINE.match(last)
    if not found or not head.startswith(found.group(1)):
        raise Refused(f"the review does not end with a verdict for {head[:7]}")
    gh("pr", "comment", number, "--body", text)


def publish_plan(output: Path, number: str, tree: Path, repo: str, run_id: str, gh: Any) -> None:
    plan = json.loads(scratch_text(output, PUBLISH_FILE))
    branch = plan.get("branch") if isinstance(plan, dict) else None
    if not isinstance(branch, str) or not BRANCH.fullmatch(branch):
        raise Refused(f"the branch {branch!r} is not an intent/* or spec/* branch")
    comments = plan.get("comments") or []
    if not isinstance(comments, list) or any(not isinstance(c, str) or "verdict:" in c.lower() for c in comments):
        raise Refused("a comment is not text or holds a verdict line")
    token = os.environ["GH_TOKEN"]
    with tempfile.TemporaryDirectory(prefix="publish-", dir=output.parent) as folder:
        fresh = Path(folder)
        bare = quiet_env()
        git_in(fresh, bare, "init", "-q")
        git_in(fresh, bare, "fetch", "-q", "--no-tags", str(tree), f"refs/heads/{branch}:refs/role/{branch}")
        full = quiet_env(token, repo)
        git_in(fresh, full, "remote", "add", "origin", f"https://github.com/{repo}")
        git_in(fresh, full, "fetch", "-q", "--no-tags", "origin", "+refs/heads/*:refs/remotes/origin/*")
        remote = git_in(fresh, full, "branch", "-r", "--format=%(refname:short)").split()
        default = git_in(fresh, full, "ls-remote", "--symref", "origin", "HEAD").split()[1].replace("refs/heads/", "origin/")
        base = f"origin/{branch}" if f"origin/{branch}" in remote else default
        new = git_in(fresh, full, "rev-list", f"{base}..refs/role/{branch}").split()
        if f"origin/{branch}" in remote and subprocess.run(
                ["git", "merge-base", "--is-ancestor", base, f"refs/role/{branch}"], cwd=fresh, env=full).returncode:
            raise Refused(f"the run's {branch} does not build on the pushed one: a push would be forced")
        for commit in new:
            files = git_in(fresh, full, "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--root", commit).split("\n")
            outside = [f for f in files if f and not f.startswith("docs/changes/")]
            if outside:
                raise Refused(f"commit {commit[:7]} touches {', '.join(outside[:3])}, outside docs/changes/")
        opened = json.loads(gh("pr", "list", "--head", branch, "--state", "open", "--json", "number") or "[]")
        title, body = plan.get("title"), plan.get("body")
        if not opened and (not isinstance(title, str) or not isinstance(body, str) or not title.strip()):
            raise Refused("no title and body for the PR")
        target, pushed = branch, bool(new)
        if new and subprocess.run(["git", "push", "-q", "origin", f"refs/role/{branch}:refs/heads/{branch}"], cwd=fresh,
                                  env=full, capture_output=True).returncode:
            target = f"wip/{branch}-{run_id}"
            git_in(fresh, full, "push", "-q", "origin", f"refs/role/{branch}:refs/heads/{target}")
        picked = plan.get("picked_up")
        if pushed and target == branch and isinstance(picked, str) and re.fullmatch(rf"wip/{re.escape(branch)}-\d+", picked):
            git_in(fresh, full, "push", "-q", "origin", "--delete", picked)
    if target == branch and not opened:
        gh("pr", "create", "--head", branch, "--title", title, "--body", body)
    for comment in comments:
        gh("pr" if target == branch else "issue", "comment", branch if target == branch else number, "--body", comment)
    if target != branch:
        gh("issue", "comment", number, "--body", "\n".join((
            f"**Summary:** the push to `{branch}` was rejected; the commits of this run are on `{target}`.",
            f"Needed from the owner: set `role:plan` on the PR of `{branch}`", f"Changed: `{target}`",
            "Next: that run picks the commits up")))


def own_git(tree: Path) -> Dict[str, str]:
    return {**quiet_env(), "GIT_DIR": str(tree / ".git"), "GIT_WORK_TREE": str(tree)}


def nested_entries(tree: Path) -> List[str]:
    entries = git_in(tree, own_git(tree), "ls-files", "--stage", "-z").split("\0")
    return [entry.split("\t", 1)[1] for entry in entries if entry.startswith("160000 ")]


def replace_git(tree: Path) -> None:
    for path in (tree, tree / ".git"):
        if path.is_symlink() or not path.exists():
            continue
        if hasattr(os, "chflags"):
            os.chflags(path, 0)
            subprocess.run(["/bin/chmod", "-N", str(path)], capture_output=True)
        os.chmod(path, 0o700)
    if os.path.lexists(tree / ".git"):
        os.rename(tree / ".git", Path(tempfile.mkdtemp(prefix="refused-git-", dir=tree)) / "git")
    git_in(tree, quiet_env(), "init", "-q", "--template=", str(tree))


def drop_nested(tree: Path) -> int:
    index, lock = tree / ".git" / "index", tree / ".git" / "index.lock"
    try:
        if lock.is_dir() and not lock.is_symlink():
            shutil.rmtree(lock)
        lock.unlink(missing_ok=True)
        if os.path.lexists(index) and not stat.S_ISREG(os.lstat(index).st_mode):
            raise Refused("the index is not a regular file")
        nested = nested_entries(tree)
        if nested:
            git_in(tree, own_git(tree), "update-index", "--force-remove", "--", *nested)
            print(f"nested repositories left out of the index: {', '.join(nested)}")
        if nested_entries(tree):
            raise Refused("nested repositories are still in the index")
    except (Refused, OSError, ValueError) as error:
        print(f"drop-nested: refused, no git command may run in this tree: {error}", file=sys.stderr)
        replace_git(tree)
        return 1
    return 0


def publish(role: str, number: str, output: Path, head: str, tree: Path) -> int:
    def gh(*args: str) -> str:
        res = subprocess.run(["gh", *args], cwd=output.parent, env=quiet_env(os.environ.get("GH_TOKEN")),
                             capture_output=True, text=True)
        if res.returncode:
            raise Refused(f"gh {' '.join(args[:2])} failed: {one_line(res.stderr, 300)}")
        return res.stdout
    try:
        if role == "reviewer":
            publish_review(output, number, head, gh)
        else:
            publish_plan(output, number, tree, os.environ.get("GH_REPO", ""), os.environ.get("GITHUB_RUN_ID", "0"), gh)
    except (Refused, OSError, ValueError, KeyError, IndexError) as error:
        print(f"publish: refused: {error}", file=sys.stderr)
        return 1
    print("publish: done")
    return 0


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
    publishing = commands.add_parser("publish")
    publishing.add_argument("role", choices=PUBLISHED)
    publishing.add_argument("--number", required=True)
    publishing.add_argument("--output", type=Path, required=True)
    publishing.add_argument("--head", default="")
    commands.add_parser("drop-nested")
    reporting = commands.add_parser("report-limit")
    reporting.add_argument("--output", type=Path, required=True)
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
        elif args.command == "publish":
            return publish(args.role, args.number, args.output, args.head, Path.cwd().resolve())
        elif args.command == "drop-nested":
            return drop_nested(Path.cwd().resolve())
        elif args.command == "report-limit":
            return report_after_ci(args.output)
        else:
            return post_report(args.number, args.output)
    except (MatrixError, LauncherError) as error:
        print(f"model_run: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
