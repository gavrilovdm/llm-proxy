from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
if HERE.name == "roles":
    sys.path.insert(0, str(HERE.parent / "trace"))
    sys.path.insert(0, str(HERE.parent))
else:
    sys.path.insert(0, str(HERE))
from masking import mask  # noqa: E402

ENDPOINT = "https://cloud.langfuse.com/api/public/otel/v1/traces"
HELPER = Path("/Library/ClaudeCode/otel-headers.sh")
STATUS = re.compile(r"\b(?:http(?:/[\d.]+)?|status(?: code)?|error)\s*[:=]?\s*([45]\d\d)\b", re.I)
RETRY = re.compile(r"\b(?:reconnecting|retrying|retry attempt|backoff|backing off)\b", re.I)
ATTEMPT = re.compile(r"\b(\d{1,6})\s*/\s*(\d{1,6})\b")
DELAY = re.compile(r"\b(?:in|after|for|backoff[:=]?)\s*(\d{1,9}(?:\.\d{1,6})?)\s*(ms|milliseconds?|seconds?|s)\b", re.I)
NETWORK = re.compile(r"stream disconnected before completion|connection (?:reset|refused|closed)|network (?:error|is unreachable)|"
                     r"dns (?:error|lookup)|timed? ?out|error sending request|failed to connect|"
                     r"temporarily unavailable|too many requests|rate limit|retries exhausted", re.I)
MAX_TOOLS = 50
QUOTA = re.compile(r"hit your\b.*?\blimit|insufficient_quota|usage limit (?:reached|exceeded)", re.I)
CODEX_QUOTA = re.compile(r"\busage limit has been reached\b", re.I)


def diagnostics(message, *, codex=False):
    match = STATUS.search(message)
    status = int(match[1]) if match else None
    if codex and status == 503:
        reason = "network"
    elif QUOTA.search(message) or (codex and (status == 429 or CODEX_QUOTA.search(message))):
        reason = "usage-limit"
    elif status:
        reason = "network" if status in (408, 429) or status >= 500 else "error"
    else:
        reason = "network" if NETWORK.search(message) else "error"
    event = {"kind": "error", "reason": reason}
    if status:
        event["status"] = status
    if not RETRY.search(message):
        return [event]
    wait = {**event, "kind": "backoff"}
    if count := ATTEMPT.search(message):
        wait.update(attempt=int(count[1]), maximum=int(count[2]))
    if delay := DELAY.search(message):
        wait["delay_ms"] = round(float(delay[1]) * (1 if delay[2].lower().startswith("m") else 1000))
    return [event, wait]


def retries(messages):
    events = []
    for message in messages:
        if message.get("subtype") != "api_retry":
            continue
        info = {k: message[key] for k, key in (("status", "error_status"), ("attempt", "attempt"),
                                               ("delay_ms", "retry_delay_ms"), ("maximum", "max_retries"))
                if isinstance(message.get(key), int)}
        events.extend([{"kind": "error", **info}, {"kind": "backoff", **info}])
    return events


def text(value):
    value = mask(value)
    return (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))[:20000]


def attribute(key, value):
    if isinstance(value, list):
        return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": v} for v in value]}}}
    return {"key": key, "value": {"stringValue": str(value)}}


def span(trace_id, name, kind, start, end, metadata, parent=None, error=None, **values):
    fields = {"langfuse.observation.type": kind,
              **{f"langfuse.observation.metadata.{k}": v for k, v in metadata.items() if v is not None},
              **{f"langfuse.observation.{k}": v for k, v in values.items() if v is not None}}
    span_id = secrets.token_hex(8)
    result = {"traceId": trace_id, "spanId": span_id, "kind": 1, "name": name,
              "startTimeUnixNano": str(start), "endTimeUnixNano": str(end)}
    if parent:
        result["parentSpanId"] = parent
    if error:
        fields.update({"langfuse.observation.level": "ERROR", "langfuse.observation.status_message": error})
        result["status"] = {"code": 2, "message": error}
    result["attributes"] = [attribute(k, v) for k, v in fields.items()]
    return result


def post(spans, authorization):
    data = {"resourceSpans": [{"resource": {"attributes": [attribute("service.name", "roles")]},
                              "scopeSpans": [{"scope": {"name": "hub-roles"}, "spans": spans}]}]}
    request = urllib.request.Request(ENDPOINT, data=json.dumps(data).encode(), headers={
        "Content-Type": "application/json", "x-langfuse-ingestion-version": "4", "Authorization": authorization})
    with urllib.request.urlopen(request, timeout=5) as response:
        result = json.loads(response.read() or b"{}")
    if int((result.get("partialSuccess") or {}).get("rejectedSpans") or 0):
        raise RuntimeError("partial export")


def warning(error):
    print(f"::warning title=No Langfuse trace::role export failed ({type(error).__name__})", file=sys.stderr)


def send(spans, role, cwd=None, session=None, number=None):
    if cwd is not None:
        from common import enabled_module
        enabled = enabled_module(cwd, "trace")
        if enabled is None:
            return
        from common import hub_repo
        repo = hub_repo(cwd)[1]
        result = subprocess.run([str(HELPER)], capture_output=True, text=True, timeout=5, check=True)
        auth = json.loads(result.stdout)["Authorization"]
    else:
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        session = f"{repo}#{number or os.environ.get('NUMBER', '')}"
        public, secret = os.getenv("LANGFUSE_PUBLIC_KEY"), os.getenv("LANGFUSE_SECRET_KEY")
        if public and secret:
            auth = "Basic " + base64.b64encode(f"{public}:{secret}".encode()).decode()
        else:
            headers = os.getenv("OTEL_EXPORTER_OTLP_HEADERS", "")
            auth = next((urllib.parse.unquote(h.split("=", 1)[1]) for h in headers.split(",")
                         if h.strip().lower().startswith("authorization=")), "")
            if not auth:
                return
    attrs = {"langfuse.session.id": session, "langfuse.environment": "local" if cwd else "ci",
             "langfuse.trace.tags": [role, f"repo:{repo}", "source:launcher"]}
    for item in spans:
        item["attributes"].extend(attribute(k, v) for k, v in attrs.items())
    post(spans, auth)


def event_spans(trace_id, parent, metadata, events, at):
    for event in events:
        name = event["kind"]
        error = event.get("reason", "error") if name == "error" else None
        yield span(trace_id, name, "event", at, at, {**metadata, **event}, parent, error)


def preflight(text):
    for part, name in (("is not installed", "missing-program"), ("no readable key", "proxy-key"), ("sign-in", "sign-in"),
                       ("requirements.toml", "requirements"), ("managed proxy", "proxy"),
                       ("guards do not hold", "guard"), ("guards were not checked", "guard-check"), ("PermissionError", "PermissionError"),
                       ("TimeoutExpired", "timeout"), ("hub's files", "missing-kit")):
        if part in text:
            return name
    return "unavailable"


def attempt(job, outcome, session):
    try:
        local = job.place == "session"
        choice = job.choice
        model = choice.model if choice else "no model"
        metadata = {"role": job.role, "provider": choice and choice.provider, "model": choice and choice.model,
                    "effort": choice and choice.effort, "failure": outcome.failure,
                    "run_id": os.getenv("GITHUB_RUN_ID"), "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT")}
        if not outcome.role_started:
            metadata["cause"] = preflight(outcome.text)
        trace_id = secrets.token_hex(16)
        start, end = outcome.started_ns, outcome.ended_ns
        generation = job.provider.get("adapter") == "codex" and outcome.role_started
        details = {}
        if generation:
            tokens = outcome.tokens
            usage = {"input": tokens["input"] - tokens["cached_input"], "input_cached_tokens": tokens["cached_input"],
                     "output": tokens["output"]}
            details = {"model.name": model, "usage_details": json.dumps(usage), "input": text(job.task),
                       "output": text(outcome.text) if not outcome.failure else None}
            if outcome.cost_usd is not None:
                details["cost_details"] = json.dumps({"total": outcome.cost_usd})
        events = list(outcome.events)
        if outcome.failure and (not events or events[-1].get("reason") != outcome.failure or events[-1]["kind"] != "error"):
            events.append({"kind": "error", "reason": outcome.failure})
        if not generation and not events:
            return
        shown = outcome.tools[:MAX_TOOLS]
        total = len(outcome.tools) if len(outcome.tools) > len(shown) else None
        root = span(trace_id, f"{job.role}: {model}", "generation" if generation else "span",
                    start, end, {**metadata, "tools_total": total}, error=outcome.failure, **details)
        spans = [root, *event_spans(trace_id, root["spanId"], metadata, events, end)]
        for tool in shown:
            inputs = {k: tool[k] for k in ("command", "server", "tool", "arguments", "changes", "query", "prompt") if k in tool}
            outputs = {k: tool[k] for k in ("aggregated_output", "result", "status", "exit_code", "agents_states") if k in tool}
            spans.append(span(trace_id, tool["type"], "tool", end, end, metadata, root["spanId"],
                              "tool failed" if tool.get("exit_code") or tool.get("status") == "failed" else None,
                              input=text(inputs) if inputs else None, output=text(outputs) if outputs else None))
        send(spans, job.role, job.cwd if local else None, session)
    except Exception as error:
        warning(error)


def watch_event(run, role, action, reset):
    try:
        details = {"role": role, "run_id": run["id"], "run_attempt": run["run_attempt"], "reason": "usage-limit",
                   "reset_at": reset.isoformat() if reset else None}
        key = f"{os.getenv('GITHUB_REPOSITORY')}:{run['id']}:{run['run_attempt']}:{role}:{action}"
        digest = hashlib.sha256(key.encode()).hexdigest()
        now = time.time_ns()
        event = span(digest[:32], action, "event", now, now, details)
        event["spanId"] = digest[32:48]
        send([event], role, number=run.get("number"))
    except Exception as error:
        warning(error)


def claude_events(output, role, conclusion):
    try:
        messages = json.loads(output.read_text()) if output.exists() else []
        events = retries(messages)
        result = next((m for m in reversed(messages) if m.get("type") == "result"), {})
        if result.get("is_error") or conclusion == "failure":
            reason = "max-turns" if result.get("subtype") == "error_max_turns" else diagnostics(str(result.get("result")))[0]["reason"]
            events.append({"kind": "error", "reason": reason})
        if events:
            record = output.with_name("model-record.json")
            metadata = json.loads(record.read_text())["claude"] if record.exists() else {"role": role, "provider": "anthropic"}
            metadata.update(run_id=os.getenv("GITHUB_RUN_ID"), run_attempt=os.getenv("GITHUB_RUN_ATTEMPT"))
            send(list(event_spans(secrets.token_hex(16), None, metadata, events, time.time_ns())), role)
    except Exception as error:
        warning(error)


if __name__ == "__main__":
    claude_events(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
