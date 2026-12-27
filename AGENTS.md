# llm-proxy

Parent: [hub/projects/non-work/agents-ai](https://github.com/gavrilovdm/hub/blob/main/domains/projects/non-work/agents-ai/AGENTS.md)

Links: [ai-agent-layer](https://github.com/gavrilovdm/ai-agent-layer), [vacancy-parser](https://github.com/gavrilovdm/vacancy-parser), [job-agent](https://github.com/gavrilovdm/job-agent), [gavrisalive](https://github.com/gavrilovdm/gavrisalive) and [landing-factory](https://github.com/gavrilovdm/landing-factory) reach the LLM through it (`127.0.0.1:8787`); what each of them expects from the proxy is in `tests/consumer-contracts.test.ts`

## What it is

An OpenAI-compatible proxy to two subscriptions: it accepts requests in the OpenAI format, checks the `cpx_...` key and chooses the subscription by the model name. `gpt-*` and `cpxastra`/`cpxsol`/`cpxluna` go to the OpenAI Responses API with the ChatGPT session, the rest go to the Anthropic Messages API with the OAuth token of the Claude Code session. Works for Cursor and any OpenAI client.

## Commands

```bash
npm install
npm run build       # tsc → dist/
npm test            # vitest
npm run typecheck
node dist/cli.js start   # proxy on 127.0.0.1:8787, healthz: /healthz
node dist/cli.js report --out ~/reports/llm-$(date +%F).md   # weekly report; --no-llm — numbers only, --proxy <url> — another proxy
npm start                # scripts/up.sh: the missing steps (install, build, session import, key) and a start in the foreground
```

## Structure

- `src/cli.ts` — CLI: `import-claude-code`, `openai login`, `openai logout`, `key`, `start`, `status`, `install-service`, `update`
- `src/startup.ts`, `src/status.ts` — which subscriptions are ready (at least one is needed to start) and the `status` report
- `src/openai/` — the ChatGPT subscription: sign-in and session (`login.ts`, `token-provider.ts`, `~/.llm-proxy/openai.json`), translating chat into Responses and back (`chat-request.ts`, `chat-response.ts`), the native `/v1/responses` (`responses-request.ts`, `native-response.ts`), web search for Codex on `/v1/alpha/search`, run through the Responses API because the alpha address is not part of the official access (`search-request.ts`; the format is captured from Codex, not documented), sending and errors (`forward.ts`, `stream.ts`, `failure.ts`)
- `src/router/` — profiles (`profiles.ts`, shipped and from `~/.llm-proxy/router.json`), the cooldown of each subscription and, after a 429, of each model by its upstream name (`cooldowns.ts`, in memory), the choice and the order of candidates (`router.ts`), the classifier that can only raise a tier (`classifier.ts`), and `/v1/route` with `/v1/route/report` for agent runtimes (`routes.ts`); `auto/<profile>` chat requests go through `forwardAuto` in `src/proxy/server.ts`, which hands each attempt a fallback hook that is used only before the first byte of the answer
- `src/proxy/` — HTTP server and routing; `call-record.ts` — the journal, the `usage` line and the span of one call for both subscriptions; `telemetry.ts` — an OpenTelemetry span and metrics for every chat request (API only, a no-op without the SDK)
- `src/dashboard/` — the `/dashboard` dashboard: `usage-file.ts` (the call journal `~/.llm-proxy/usage.jsonl`), `aggregate.ts` (the summary for the page), `routes.ts` (the page without a key, the API with a key), `page.ts` (the page itself, no external requests)
- `src/telemetry-sdk.ts` — turns on OTLP export in `start` if `OTEL_EXPORTER_OTLP_ENDPOINT` is set (or is in `~/.llm-proxy/otel.env`)
- `src/adapters.ts` — OpenAI ↔ Anthropic conversion; images (`image_url`) from user messages go to Anthropic as an `image` block (`proxy/openai-adapter.ts`)
- `src/auth/`, `src/keys.ts` — the OAuth session and `cpx_` keys; the redirect URI of the login is `http://localhost:<port>/callback` (Anthropic does not accept `127.0.0.1`), while we listen only on `127.0.0.1`
- `src/home.ts` — the state directory `~/.llm-proxy`; moves `~/.cursor-proxy` (the project's old name) and reads `CURSOR_PROXY_*` as a fallback for `LLM_PROXY_*`
- `src/service/` — launchd (`com.llm-proxy`; the old `com.cursor-proxy` is removed by `install-service`) / systemd
- `src/report/` — the `report` command: pulls observations from Langfuse (`/api/public/v2/observations`, without the `io` fields; only the needed attributes are kept from the metadata), counts calls, errors, tokens and p50/p95 by `cpx.project` × model against the previous period, and gives the aggregates (without traces) to an LLM for a short analysis. The keys are in `~/.llm-proxy/report.env`: `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `CPX_API_KEY`
- `AGENT_SETUP.md` — step-by-step setup for an agent (Mac, server, connecting a project)
- `tests/consumer-contracts.test.ts` — consumer contracts: one `describe` per repository from "Links", the requests and the response fields they read are taken from their code; the upstream is a stub

## Conventions and pitfalls

- Never print, log or commit a `cpx_...` key or the contents of `~/.llm-proxy/`.
- Do not open port 8787 to the outside: public access only through ngrok or a reverse proxy with TLS.
- The text of prompts and responses goes into spans only with `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`: the prompts of all projects pass through the proxy, including ones with personal data.
- The ChatGPT subscription does not accept everything (checked live 2026-12-22): functions go inside a namespace, and a forced `tool_choice` by name does not find the function there, so the proxy leaves one function and sends `required`; `temperature`, `max_output_tokens`, `service_tier` are dropped; `json_object` requires the word JSON in the messages; `output` in `response.completed` is sometimes empty, so the response is assembled from the events.
- On `/v1/responses` the session headers of Codex (`session-id`, `thread-id`, `x-client-request-id`, `x-codex-window-id`, `x-codex-turn-state`) go to OpenAI, and `x-codex-turn-state` comes back; every other client header stays here. The list is in `src/openai/stream.ts`. Watch the share of `cacheRead` in `usage.jsonl` when you change this path: it fell from about 94% to 38% when Codex moved behind the proxy.
- `GET /v1/models?client_version=…` is Codex: it gets OpenAI's catalog as it is, with `multi_agent_version` `v2` and `v3` changed to `v1` (`toCodexCatalog` in `src/openai/models.ts`). In any other format Codex silently uses its built-in catalog, and the first subagent ends the run with 400 `subscription_sharing_unsupported_capability` (checked live 2026-12-27, Codex 0.180.0-alpha.5.1). After an update of Codex or a change in OpenAI's catalog check one run with a subagent; when it ends with that 400, look at the `multi_agent_version` values in the catalog.
- An OpenAI refresh token is single-use: do not copy `openai.json` between machines, each one has its own `openai login`.
- The `usage project=… model=… in=… out=…` line in the log and the span attributes are a format for consumers (the dashboard, log parsing); change them deliberately.
- One proxy per machine. A failed test in `consumer-contracts.test.ts` names the consumer that the change breaks: a breaking change goes only together with a task in that consumer's repository. A new consumer means a new `describe` there and a line in "Links".
- Comments and git: code without explaining comments and JSDoc, only `WORKAROUND:` and `SECURITY:` are allowed (`hub/engineering/design.md`). `.claude/kit.json` connects hub's shared hooks: merging and the history of the main branch are protected by `merge_gate`. The `changes` module: a change larger than a small fix goes through the chain `intent.md` → `spec.md` → `plan.md` in `docs/changes/<date>-<slug>/` (`hub/engineering/changes.md`); CI compares the diff with the plan and the requirement IDs with the tests, and forbids explaining comments in new lines.
- The roles (`.github/workflows/roles.yml`, the `roles` and `review` modules from hub) are the same files as in hub, with no edits of our own. The repository is public, so during a run the model's full output is turned off and only numbers go into the artifact, the roles do not take PRs from forks or discussions with other people's comments (the `role_check.py trusted` check stands right before every model run), and a verdict is accepted only from the reviewer's App. This protection is held by `tests/roles-public.test.ts`; `tests.yml` runs it and the other tests in CI. An update comes as a `kit/update` PR from hub (`scripts/kit.py update`); the names of this repository's workflows are in `settings` in `.claude/kit.json`. The review rules are in `REVIEW.md`.
- Issues, pull requests (title, description, comments) and text in the repository are in English.
- A new model for a profile goes into `SHIPPED_PROFILES` in `src/router/profiles.ts` and the README table; consumers of `auto/<profile>` get it without a change of their own.
- A new model came out → check `temperature`, `tool_choice` and `response_format` on it through the proxy: the rules in `src/proxy/openai-adapter.ts` are set by model name, and without a new entry there the model answers 400. Then update the tables in the README, section Models. Move the `cpx*` aliases to a new model only with the owner's consent: all consumers use them.
