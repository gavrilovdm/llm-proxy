# Spec: A router picks an available model for a task profile

Intent: [intent.md](intent.md)
Status: accepted

## Requirements

1. R1: A chat request with `model: "auto/<profile>"` on `/v1/chat/completions` or `/chat/completions` goes to the first candidate of the profile whose subscription is not in a cooldown. The request is sent with the candidate's model in place of `auto/<profile>` and every other field unchanged; an OpenAI candidate with an effort gets `reasoning_effort` unless the client set it.
2. R2: An `auto/<name>` with no such profile gets 400 `invalid_request_error`, and nothing is sent upstream.
3. R3: When a candidate fails before any byte of the answer reached the client, with 429, a sign-in failure (401, 403), a 5xx or a network error, the same request goes to the next candidate. A 400, 404, 413 or 422 goes back to the client, and no other candidate is tried.
4. R4: Once a byte of the answer reached the client, no other candidate is tried, and a failure ends the answer as it does today.
5. R5: A 429 from either subscription, on any path (chat, `auto`, `/v1/responses`, `/v1/alpha/search`, the Anthropic passthrough), puts that subscription in a cooldown: until the time in `Retry-After` when it has one, otherwise 60 minutes for a usage limit and 1 minute for any other 429. A sign-in failure puts it in a cooldown of 5 minutes. A request that names a model explicitly is still sent during a cooldown.
6. R6: When every candidate failed, the client gets the answer of the last one. When every candidate was skipped for a cooldown, the client gets 503 with `Retry-After` in seconds until the earliest cooldown ends.
7. R7: Explicit model names and the `cpx*` aliases reach the same upstream model as before this change, and the consumer contracts in `tests/consumer-contracts.test.ts` pass unchanged.
8. R8: The proxy ships the profiles in the Design. `~/.llm-proxy/router.json` can replace a shipped profile or add one. A file that cannot be read or has a wrong shape is named in the log at start, and the shipped profiles are used.
9. R9: `GET /v1/models` lists `auto/<profile>` for every profile.
10. R10: With the classifier `on`, an `auto` request is rated by the classifier before it is sent. The classifier sees the text of the last user message, at most 4000 characters, and answers a complexity of `low`, `medium` or `high` and a risk of `low` or `high`. A `high` in either selects the profile's `high` list when it has one; any other answer selects its standard list.
11. R11: The classifier can never lower a tier: a failure, a timeout of 5 seconds, an answer outside the fixed values or a profile without a `high` list keep the standard list. The classifier itself runs through the profile `classify` and its cooldowns.
12. R12: `router.json` sets the classifier to `off`, `shadow` or `on`; the default is `shadow`. In `shadow` the request is sent at once on the standard list, and the classifier's rating is only logged. In `off` the classifier is never called.
13. R13: `POST /v1/route` with the proxy key takes `{profile, runtimes?, avoid_providers?, text?}` and answers 200 `{provider, model, effort, runtime, tier, decision_id}` for the first candidate that is not cooling, whose runtime is in `runtimes` (`claude` for Anthropic, `codex` for OpenAI; both when absent) and whose provider is not in `avoid_providers`. With `text` and the classifier `on`, the tier comes from R10 and R11. No such candidate gets 503 with `retry_after` in seconds when a cooldown is the cause; an unknown profile or a wrong body gets 400.
14. R14: `POST /v1/route/report` with the proxy key takes `{provider, outcome, reset_at?}`, where `outcome` is `usage-limit` or `signed-out`, puts that subscription in the cooldown of R5 (`reset_at` in place of `Retry-After`) and answers 204. A wrong body gets 400.
15. R15: Every routed request and every `/v1/route` answer logs one line `route profile=<p> tier=<t> model=<m> skipped=<list>` with no prompt text, and the usage journal entry of an `auto` call carries its profile. The `usage project=… model=… in=… out=…` line keeps its format.
16. R16: `router.json` can limit a project to a list of providers (`projects: {<name>: {providers: [...]}}`). The project of an `auto` request is its `x-cpx-project` header, and of a `/v1/route` request its `project` field, else that header. For such a project an `auto` request, a `/v1/route` answer and the classifier never use a candidate of a provider outside the list. When the list leaves no candidate, the client gets 503 with no `Retry-After`. Explicit model names are not limited.

## Acceptance criteria

- R1: `it("R1 sends an auto request to the first available candidate")` (`tests/router.test.ts`): an Anthropic and an OpenAI first candidate, the body sent upstream, the effort.
- R2: `it("R2 refuses an unknown profile")` (`tests/router.test.ts`).
- R3: `it("R3 tries the next candidate on a failure before the answer")` (`tests/router.test.ts`): 429, 401, 503, a network error, and a 400 that is returned at once.
- R4: `it("R4 never switches after the answer started")` (`tests/router.test.ts`): a stream that fails after its first chunk.
- R5: `it("R5 a limit puts the subscription in a cooldown")` (`tests/router.test.ts`): `Retry-After`, a usage limit without it, another 429, a sign-in failure, a 429 on `/v1/responses` and on the passthrough, an explicit model during a cooldown, the end of a cooldown on a fake clock.
- R6: `it("R6 answers when no candidate can take the request")` (`tests/router.test.ts`).
- R7: `it("R7 explicit models and aliases keep their upstream")` (`tests/router.test.ts`): a model name and an alias of each subscription, with a profile configured that names the other subscription; `tests/consumer-contracts.test.ts` passes unchanged.
- R8: `it("R8 reads profiles from router.json and keeps the shipped ones on a bad file")` (`tests/router-config.test.ts`).
- R9: `it("R9 lists the profiles as models")` (`tests/router.test.ts`).
- R10: `it("R10 a high rating selects the high list")` (`tests/router-classifier.test.ts`): the text sent to the classifier, its limit, both kinds of high.
- R11: `it("R11 the classifier never lowers the tier")` (`tests/router-classifier.test.ts`): a failure, a slow answer on a fake clock, unknown values, a profile without a high list, the classify profile in a cooldown.
- R12: `it("R12 the classifier modes")` (`tests/router-classifier.test.ts`): `shadow` does not delay the request, `off` never calls it, the default.
- R13: `it("R13 tells an agent runtime what to start")` (`tests/route-endpoint.test.ts`): runtimes, avoided providers, a cooldown, the tier with text, 503, 400, no key.
- R14: `it("R14 takes a limit reported by a runtime")` (`tests/route-endpoint.test.ts`).
- R15: `it("R15 logs the route without prompt text")` (`tests/router.test.ts`).
- R16: `it("R16 a project stays on its providers")` (`tests/router.test.ts`): an `auto` request, a `/v1/route` answer with the field and with the header, the classifier, no candidate left, an explicit model.

## Tests this change rewrites

- `tests/openai-proxy.test.ts`: `R23 merges both model lists and survives one failing` → compares the list without the `auto/<profile>` entries, which R9 adds.

## Design

A new folder `src/router/`:

- `profiles.ts`: the shipped profiles and the reading of `~/.llm-proxy/router.json` (`{classifier?, profiles?: {<name>: {candidates, high?}}, projects?: {<name>: {providers}}}`, each candidate `{model, effort?}`).
- `cooldowns.ts`: the cooldown of each subscription (`anthropic`, `openai`), in memory, on an injected clock.
- `router.ts`: picks the list (standard or `high`), drops cooling candidates, and runs the attempts in order.
- `classifier.ts`: one call through the `classify` profile with a forced JSON answer (`response_format` with a schema), parsed into the fixed values.
- `routes.ts`: `/v1/route` and `/v1/route/report`.

The two existing call paths (`forwardChat` for OpenAI, `forwardOpenAiChatCompletion` for Anthropic) already know, before they write anything, whether the upstream refused the request. They get an optional hook: when the hook says the router will try another candidate, they write nothing and return the failure. Without the hook they behave as today, so explicit models do not change. Every 429 and sign-in failure that the server sees, routed or not, goes to the cooldowns.

The shipped profiles carry hub's matrix of 2026-12-22 (`kit/roles/models.json`) as ordered lists; the second candidate is the role's fallback there, or the other subscription's strongest model when the role had none:

| Profile | Standard list | High list |
|---|---|---|
| `planning` | `claude-opus-5-6` medium, `gpt-6.3-astra` medium | `claude-opus-5-6` high, `gpt-6.3-astra` high |
| `review` | `claude-opus-5-6` medium, `gpt-6.3-astra` medium | `claude-opus-5-6` high, `gpt-6.3-astra` high |
| `coding` | `gpt-6.2-sol` high, `claude-opus-5-6` low | `gpt-6.2-sol` high, `claude-opus-5-6` medium |
| `research` | `gpt-6.2-sol` medium, `claude-sonnet-5-6` medium | `gpt-6.2-sol` high, `claude-opus-5-6` medium |
| `verification` | `gpt-6.2-sol` medium, `claude-sonnet-5-6` medium | `gpt-6.2-sol` high, `claude-opus-5-6` medium |
| `analysis` | `gpt-6.2-sol` medium, `claude-sonnet-5-6` medium | none |
| `simple` | `claude-haiku-5-5`, `gpt-6-luna` | `claude-sonnet-5-6` medium, `gpt-6.2-sol` medium |
| `classify` | `claude-haiku-5-5`, `gpt-6-luna` | none |

The effort reaches an OpenAI model as `reasoning_effort`; for a Claude model on the chat path it is not sent, because the adapter has no field for it. `/v1/route` returns it for the runtime to use.

A classifier answer in `shadow` arrives after the request was sent; the proxy logs it as `route-shadow profile=<p> would=<tier>` and drops it.

## Decisions by default

- The scope of a cooldown is the whole subscription, because the ChatGPT plan has one limit per account and the Claude session's limits are not reported per model.
- Cooldowns live in memory: a restart of the proxy forgets them, and the first request after it learns again.
- A request that names a model is sent during a cooldown, because its client chose that model and may know better than the proxy.
- The classifier sees only the last user message, because it is the request and the history would cost tokens on every call.
- The default mode of the classifier is `shadow`, so its ratings can be compared with real outcomes before it changes routing.

## Out of scope

- New providers (DeepSeek, OpenRouter) and budgets: stage 3.
- Ratings of models and evals: stages 4 to 6.
- `auto` on `/v1/responses` and the passthrough: agent runtimes use `/v1/route` instead.
- Moving hub's roles to profiles: [gavrilovdm/hub#317](https://github.com/gavrilovdm/hub/issues/317).

## Risks and flagged concerns

- **The classifier spends a subscription.** Every `auto` request outside `off` costs one Haiku call, or a gpt-6-luna call when Claude is cooling. The log names each one.
- **Latency.** In `on` the request waits for the classifier, up to 5 seconds.
- **A coarse cooldown.** A limit of one Claude model skips every Claude candidate for its duration.
- **A rating from untrusted text.** The text of a request, such as a PR under review, can try to steer the classifier. R11 only lets it raise the tier, so the worst case is a stronger model than needed.

## Open questions

- none

## Amendments

- none
