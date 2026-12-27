# llm-proxy

An OpenAI-compatible proxy that spends your subscriptions instead of API keys:
Claude models go through a Claude Code OAuth session, `gpt-*` models through
your ChatGPT plan. The model name picks the subscription; either one is enough
to run the proxy. It works for Cursor and for any OpenAI-compatible client in
your own code.

```text
client (OpenAI shape) -> llm-proxy :8787 -> api.anthropic.com/v1/messages   (claude-*, cpxopus...)
                                         -> api.openai.com/v1/responses     (gpt-*, cpxsol...)
                         checks the cpx_... key, converts the request, adds the OAuth token
```

**Installing with an agent:** give it [`AGENT_SETUP.md`](AGENT_SETUP.md). It
covers installing locally (macOS + ngrok), installing on a server (systemd +
HTTPS), and connecting a project.

## Quick start (macOS, local)

One command does every step below that is still missing and skips the rest:

```sh
npm start              # or: npm start -- --port 9000
```

`scripts/up.sh` installs dependencies, rebuilds only when `dist` is older than
`src`, imports the Claude Code session if no session is stored, mints a proxy key only
if none is configured (so an existing key keeps working), then starts the proxy
in the foreground. Rerunning it is safe. For a launch agent instead, run the
steps by hand:

Requires Node >= 22 and Claude Code logged in on this Mac.

```sh
git clone https://github.com/gavrilovdm/llm-proxy ~/llm-proxy
cd ~/llm-proxy && npm install && npm run build
node dist/cli.js import-claude-code   # copies the OAuth session from Keychain
node dist/cli.js openai login         # optional: gpt-* models on your ChatGPT plan
node dist/cli.js key                  # prints the cpx_... key once
node dist/cli.js install-service      # launch agent; or `start` to run in the foreground
curl http://127.0.0.1:8787/healthz    # {"status":"ok","version":"..."}
```

Your own code can use `http://127.0.0.1:8787/v1` directly. **Cursor cannot**:
it calls custom base URLs from its own servers, which refuse private
addresses. It needs a public HTTPS URL:

- **Local machine:** `ngrok http 8787`. The URL changes when ngrok restarts.
- **Server:** keep the proxy on `127.0.0.1` and put a reverse proxy with TLS
  in front of it (Caddy, or Cloudflare Tunnel). See
  [AGENT_SETUP.md, part B](AGENT_SETUP.md#part-b--server-linux-systemd-https).

## Cursor

Settings -> Models:

1. `OpenAI API Key` = the `cpx_...` key. Do not put it in the Anthropic field.
2. Turn on `Override OpenAI Base URL` and set it to `https://<public-host>/v1`.
3. Add the custom models you want from the table and pick one in chat.

| Alias | Upstream model |
| --- | --- |
| `cpxopus` | `claude-opus-5` |
| `cpxsonnet` | `claude-sonnet-5-5` |
| `cpxhaiku` | `claude-haiku-5-5` |
| `cpxastra` | `gpt-6.3-astra` |
| `cpxsol` | `gpt-6.2-sol` |
| `cpxluna` | `gpt-6-luna` |

The aliases stay on these models until a release moves them. Newer models work
by their full name, see [Models](#models).

Use the aliases, not `claude-*` names: Cursor sends `claude-*` names to its own
Anthropic provider. While the override is on, Cursor's `gpt-*` models also go
to the proxy and spend your ChatGPT plan. Tab completion keeps using Cursor's own models.

## Your own code

```text
OPENAI_BASE_URL=http://127.0.0.1:8787/v1   # or https://<public-host>/v1
OPENAI_API_KEY=cpx_...
model: cpxsonnet                           # claude-* names also work outside Cursor
```

The proxy handles the OAuth upstream's differences from a plain API key:
system text is moved into the first user turn, `temperature` is dropped for
models that refuse it (Claude 5 and later, Opus 4.7 and 4.8), empty text blocks are removed, and `response_format`
becomes a forced tool whose arguments are returned as `message.content`. These
need version >= 0.2.0; check `GET /healthz` when your project starts.

Images work from version 0.5.0: an `image_url` part in a user message (a
`data:` URL or an https link) reaches the model as an image, in the order sent.
Images in `system` and `assistant` messages are not passed.

Some Claude models refuse forced tool calls (see [Models](#models)). There the
proxy sends `tool_choice: auto` and asks for the tool in the first user turn.
The model can still answer in text, so check for the tool call or valid JSON.

## Models

Any model your subscriptions offer works by its full name. The live list,
aliases included:

```sh
curl -s http://127.0.0.1:8787/v1/models -H "Authorization: Bearer <cpx_key>"
```

Current models, checked on 2026-12-22:

| Claude model | Alias | Use it for | Forced tool calls |
| --- | --- | --- | --- |
| `claude-fable-5-2` | | the hardest reasoning, long agent runs; needs usage credits | asked in words, >= 0.6.1 |
| `claude-opus-5-6` | | Anthropic's default choice for most work | asked in words, >= 0.6.1 |
| `claude-sonnet-5-6` | | the same at half the API price of Opus | asked in words, >= 0.6.1 |
| `claude-haiku-5-5` | `cpxhaiku` | cheap, frequent calls | yes |
| `claude-opus-5` | `cpxopus` | the previous Opus generation | yes |
| `claude-sonnet-5-5` | `cpxsonnet` | the previous Sonnet | asked in words |

`response_format` uses a forced tool, so the last column applies to it too.
Fable models need usage credits on top of the Claude plan; without them they
answer 429 "Usage credits are required".
`claude-opus-4-5` retires on 2027-01-22. Details:
[models](https://platform.claude.com/docs/en/about-claude/models/overview),
[retirement dates](https://platform.claude.com/docs/en/about-claude/model-deprecations).

| ChatGPT plan model | Alias | Use it for |
| --- | --- | --- |
| `gpt-6.3-astra` | `cpxastra` | the hardest reasoning and coding |
| `gpt-6.2-sol` | `cpxsol` | everyday work and agents |
| `gpt-6.1-terra` | | images, computer use, writing |
| `gpt-6-luna` | `cpxluna` | cheap, focused, frequent calls |

Older `gpt-*` models stay in the list while OpenAI serves them. The list
depends on your plan. Details:
[models](https://developers.openai.com/api/docs/models).

## Profiles and fallback

From version 0.8.0 a client can ask for a task profile instead of a model:

```json
{ "model": "auto/review", "messages": [...] }
```

The proxy sends the request to the first candidate of the profile that is not
in a cooldown, neither its model nor its subscription. When that candidate fails before the answer
starts (a limit, a lost sign-in, a 5xx or a network error, also an error event
of a Claude stream before its first content), the same request goes to the next
one. A 400 goes straight back. Once the answer has started,
the model never changes. A limit puts the model that hit it in a cooldown until
its `Retry-After`, or for 60 minutes after a usage limit (the ChatGPT plan limits
each model on its own); a Claude account limit and a lost sign-in (5 minutes)
take the whole subscription out. A 403 or a Fable "usage credits" 429 only moves the request on.
Explicit models and the `cpx*` aliases work as before and are sent
even during a cooldown.

| Profile | Candidates, in order | High tier |
| --- | --- | --- |
| `planning`, `review` | `claude-opus-5-6` medium, `gpt-6.3-astra` medium | the same at high effort |
| `coding` | `gpt-6.2-sol` high, `claude-opus-5-6` low | `gpt-6.2-sol` high, `claude-opus-5-6` medium |
| `research`, `verification` | `gpt-6.2-sol` medium, `claude-sonnet-5-6` medium | `gpt-6.2-sol` high, `claude-opus-5-6` medium |
| `analysis` | `gpt-6.2-sol` medium, `claude-sonnet-5-6` medium | none |
| `simple` | `claude-haiku-5-5`, `gpt-6-luna` | `claude-sonnet-5-6` medium, `gpt-6.2-sol` medium |
| `classify` | `claude-haiku-5-5`, `gpt-6-luna` | none |

The effort reaches GPT models as `reasoning_effort` and Claude models as
`output_config.effort`; a `reasoning_effort` the client set takes its place. If
the Claude session refuses the effort field, the request is sent again without
it, and the log says `route effort-dropped model=…`.

`~/.llm-proxy/router.json` replaces a profile or adds one; restart the proxy
after editing it. If the file exists but is not valid, the log says so at start,
and every `auto/…` request and `/v1/route` answers 503 until it is fixed;
requests that name a model keep working:

```json
{
  "classifier": "shadow",
  "profiles": {
    "extraction": { "candidates": [{ "model": "claude-haiku-5-5" }, { "model": "gpt-6-luna" }] }
  }
}
```

**The classifier** rates the last user message of an `auto` request (complexity
and risk) with the `classify` profile. A high rating picks the profile's high
tier; it never picks a lower one, and a failure or a 5-second timeout keeps the
standard tier. `off` never calls it, `shadow` (the default) only logs
`route-shadow profile=… would=…`, and `on` waits for it. Each rating is one
Haiku or gpt-6-luna call on your subscription, with its own entry in the usage
journal.

**Agent runtimes** such as Codex and Claude Code cannot switch providers in the
middle of a run, so they ask before it:

```sh
curl -s http://127.0.0.1:8787/v1/route -H "Authorization: Bearer <cpx_key>" \
  -d '{"profile":"review","runtimes":["claude","codex"],"avoid_providers":[],"text":"optional, for the classifier"}'
# {"provider":"anthropic","model":"claude-opus-5-6","effort":"medium","runtime":"claude","tier":"standard","decision_id":"..."}
```

A runtime that hit a limit reports it, and the next route skips that
subscription:

```sh
curl -s http://127.0.0.1:8787/v1/route/report -H "Authorization: Bearer <cpx_key>" \
  -d '{"provider":"anthropic","outcome":"usage-limit","reset_at":"2026-12-26T18:30:00Z"}'
```

With `"model": "<name>"` the report cools only that model; without it, the
whole subscription.

A project can be kept on some providers: `"projects": {"job-agent":
{"providers": ["openai"]}}` in `router.json`. Its `auto` requests, its routes
(the `project` field or the `x-cpx-project` header) and its classifier calls
never use another provider; explicit models are not limited.

Every routed request logs `route profile=… tier=… model=… skipped=…`, without
prompt text. Cooldowns live in memory; a restart forgets them.

## ChatGPT plan

Needs version >= 0.6.0 and a paid ChatGPT plan.

```sh
node dist/cli.js openai login    # opens a browser; allow llm-proxy to use your plan
node dist/cli.js openai logout   # revokes the session and deletes the tokens
```

A running proxy picks up both without a restart, and from version 0.6.2 also a
later sign-in to Claude. The session lives in
`~/.llm-proxy/openai.json`.

- **Models:** any `gpt-*` name from `GET /v1/models`, or `cpxastra`, `cpxsol`,
  `cpxluna`. See [Models](#models).
- **`/v1/chat/completions`:** streaming, tools with every `tool_choice`,
  `response_format`, images, and OpenAI web search through
  `web_search_options` (links come back in `annotations`).
- **`/v1/responses`:** the native format, `gpt-*` models only. Nothing is stored
  at OpenAI, so `previous_response_id`, `conversation` and `background` return 400.
- **`/v1/alpha/search`:** web search for Codex (>= 0.7.0), when Codex uses the
  proxy as a model provider. Set `supports_standalone_web_search = true` in the
  provider's entry of its config. Each search is one more model call on your plan.
  Screenshots and image results are not available.
- **Codex models and subagents:** Codex asks for `/v1/models?client_version=…` and
  gets OpenAI's own catalog. The proxy changes one field in it: subagents work
  through function calls (`multi_agent_version: v1`), because this access refuses
  the `agent_message` items of the newer kinds.
- **Ignored parameters:** this access refuses `temperature`, `top_p`,
  `max_tokens` and similar, so the proxy drops them and logs their names. The
  length of an answer cannot be capped.
- **Limits:** calls count against the same limits as your own ChatGPT use. When
  they run out the proxy answers 429; it does not switch to Claude. See or cap
  the usage at <https://chatgpt.com/settings/usage>.

OpenAI offers this access as a preview, for open-source and locally run apps.
Paid or remotely hosted products need
[OpenAI's approval](https://openai.com/form/sign-in-with-chatgpt-interest/); read the
[preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations).

## Commands

| Command | Purpose |
| --- | --- |
| `import-claude-code` | Import the Claude Code session from macOS Keychain |
| `openai login [--port]` / `openai logout` | Connect or disconnect your ChatGPT plan |
| `key` | Create a new `cpx_...` key; the old one stops working |
| `start [--host] [--port]` | Run in the foreground (binds `127.0.0.1:8787`) |
| `install-service` / `uninstall-service` | macOS launch agent |
| `update` | Fast-forward `main`, `npm ci`, rebuild, restart the agent |
| `status [--json]` | Show what is configured, without secrets |
| `logout` | Delete the stored Claude tokens |

State lives in `~/.llm-proxy` (override with `LLM_PROXY_HOME`). Run one
proxy per machine; all projects share it.

The project used to be called cursor-proxy. On first start the proxy moves
`~/.cursor-proxy` to `~/.llm-proxy` and leaves a symlink; `CURSOR_PROXY_*`
variables still work when the `LLM_PROXY_*` one is unset; `install-service`
removes the old `com.cursor-proxy` launch agent.

## Token usage

Every OpenAI-format chat request adds a line to the proxy log once the answer
is complete (for a stream, when it ends):

```text
usage project=gavrisalive model=cpxsonnet in=2480 out=212 cache_read=0 cache_write=0
```

`project` comes from the optional `x-cpx-project` request header (letters,
digits, `.`, `_`, `-`; anything else or no header logs `unknown`). It stays on
this proxy and is not forwarded upstream. All projects share one key, so
this header is the only way to tell their spend apart.

`in` is uncached input; `cache_read` and `cache_write` are prompt-cache tokens
counted separately. Sum the lines by `project` and `model`.
Requests sent in Anthropic's own format (`/v1/messages`) are passed through as
is and do not get this line. Needs version >= 0.2.1.

## Dashboard

Open `http://127.0.0.1:8787/dashboard` (or `https://<public-host>/dashboard`)
and paste the proxy key once; the browser keeps it in localStorage. The page
shows calls, input/output/cache tokens, latency and errors for 24 hours, 7 or
30 days, a chart by project, a project × model table and the last 20 calls.
For `auto/<profile>` requests it also shows which model answered each profile
and tier, how many calls came after a skipped candidate, and what the
classifier rated and spent. The classifier's calls count in the totals.
It refreshes every 30 seconds.

Data comes from `~/.llm-proxy/usage.jsonl`: one line per OpenAI-format chat
call with project, model, tokens, duration and status — never prompts or keys.
A routed call adds its `profile`, `tier` and `skipped` models; a classifier call
adds `classifier` (its mode) and `rating`.
The page needs no key to load; its data API (`/dashboard/api/usage`) does.

## OpenTelemetry

Off by default. Set the standard OTLP variables and the proxy exports a span and
metrics for every OpenAI-format chat call:

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=https://otel.example.com     # OTLP/HTTP, JSON
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic%20...     # if the backend needs auth
OTEL_SERVICE_NAME=llm-proxy                           # optional
```

A service started by launchd or systemd does not see your shell, so the same
lines can go in `~/.llm-proxy/otel.env`, read at start.
Prompts and answers are left out of spans by default: every project's prompts
pass through this proxy, some with personal data. To see them as Input/Output in
Langfuse, add to `otel.env`:

```sh
OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true
```

The span then also carries `langfuse.observation.input`/`output` and the
standard `gen_ai.input.messages`/`gen_ai.output.messages`.

A refused export (wrong key or region, backend down) shows up in the proxy log
as `OpenTelemetry export failed: Unauthorized (401)` instead of spans silently
never arriving.

- **Span** `chat <model>` with the GenAI conventions: `gen_ai.request.model`
  (alias as sent), `gen_ai.response.model` (resolved model),
  `gen_ai.usage.input_tokens` (cache included), `gen_ai.usage.output_tokens`,
  `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`,
  plus `cpx.project` and `cpx.stream`. Failed calls get `error.type` (the
  upstream status) and an error status.
- **Trace context:** a client that sends `traceparent` gets this span as a
  child of its own trace. The header is not forwarded to Anthropic.
- **Metrics:** `gen_ai.client.token.usage` (by `gen_ai.token.type`, model and
  project) and `gen_ai.client.operation.duration`.

Any OTLP backend works; for LLM-focused views, Langfuse, Arize Phoenix and
LangSmith accept OTLP directly.

## Troubleshooting

- **Cursor answers but the proxy log shows nothing:** Cursor is not using the
  proxy. Check the base URL and that you picked a `cpx*` model.
- **`revoked` / `login_required`:** the proxy and Claude Code share one
  rotating refresh token. On macOS the proxy picks up Claude Code's newer token
  from Keychain on its own. If it does not, run `import-claude-code` and restart
  the proxy.
- **The URL or key leaked:** run `key`, update the clients, restart the proxy.

## Security

The public URL plus the `cpx_...` key give access to your Anthropic session.
Cursor sends your prompts through its own servers before they reach the proxy.
Tool calls and streaming are translated, but behaviour may not exactly match
Cursor's built-in models.

Development: `npm run build && npm run typecheck && npm test`.
