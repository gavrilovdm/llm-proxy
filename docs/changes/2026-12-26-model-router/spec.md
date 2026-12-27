# Spec: A router picks an available model for a task profile

Intent: [intent.md](intent.md)
Status: accepted

## Requirements

1. R1: A chat request with `model: "auto/<profile>"` on `/v1/chat/completions` or `/chat/completions` goes to the first candidate of the profile whose subscription is not in a cooldown. The request is sent with the candidate's model in place of `auto/<profile>` and every other field unchanged; an OpenAI candidate with an effort gets `reasoning_effort` unless the client set it.
2. R2: An `auto/<name>` with no such profile gets 400 `invalid_request_error`, and nothing is sent upstream.
3. R3: When a candidate fails before any byte of the answer reached the client, with 429, a sign-in failure (401, 403), a 5xx or a network error, the same request goes to the next candidate. Any other status, such as 400, 402, 404, 409, 413 or 422, goes back to the client, and no other candidate is tried.
4. R4: Once a byte of the answer reached the client, no other candidate is tried, and a failure ends the answer as it does today.
5. R5: A 429 from either subscription, on any path (chat, `auto`, `/v1/responses`, `/v1/alpha/search`, the Anthropic passthrough), puts that subscription in a cooldown: until the time in `Retry-After` when it has one, otherwise 60 minutes for a usage limit and 1 minute for any other 429. A usage limit is a Claude answer with the header `anthropic-ratelimit-unified-status: rejected` or an error text that says "usage limit", and an OpenAI error whose code or type holds `usage_limit`. A Claude 429 whose error text says "usage credits" refuses one model, not the subscription: it moves an `auto` request on (R3) and puts nothing in a cooldown. A 401 puts the subscription in a cooldown of 5 minutes; a 403 moves an `auto` request on and puts nothing in a cooldown. A request that names a model explicitly is still sent during a cooldown.
6. R6: When at least one candidate was tried and every tried one failed, the client gets the answer of the last one tried, also when others were skipped for a cooldown. When every candidate was skipped for a cooldown, the client gets 503 with `Retry-After` in seconds until the earliest cooldown ends.
7. R7: Explicit model names and the `cpx*` aliases reach the same upstream model as before this change, and the consumer contracts in `tests/consumer-contracts.test.ts` pass unchanged.
8. R8: The proxy ships the profiles in the Design. `~/.llm-proxy/router.json` can replace a shipped profile or add one. `llm-proxy start` reads the file. A missing file means the shipped profiles. A file that exists but cannot be read or has a wrong shape, an unknown provider in a project's list included, is named in the log at start, and then every `auto` request and every `/v1/route` request gets 503 `api_error` saying that `router.json` is not valid, with no `Retry-After` and nothing sent upstream, until the file is fixed and the proxy restarted. Requests that name a model keep working.
9. R9: `GET /v1/models` lists `auto/<profile>` for every profile.
10. R10: With the classifier `on`, an `auto` request is rated by the classifier before it is sent. The classifier sees the text of the last user message, at most 4000 characters, and answers a complexity of `low`, `medium` or `high` and a risk of `low` or `high`. A `high` in either selects the profile's `high` list when it has one; any other answer selects its standard list.
11. R11: The classifier can never lower a tier: a failure, a timeout of 5 seconds, an answer outside the fixed values or a profile without a `high` list keep the standard list. The classifier itself runs through the profile `classify` and its cooldowns.
12. R12: `router.json` sets the classifier to `off`, `shadow` or `on`; the default is `shadow`. In `shadow` the request is sent at once on the standard list, and the classifier's rating is only logged. In `off` the classifier is never called. A request to the profile `classify`, and the classifier's own call, are never rated. A `/v1/route` request with `text` is rated the same way: in `shadow` it is answered on the standard list and its rating only logged.
13. R13: `POST /v1/route` with the proxy key takes `{profile, project?, runtimes?, avoid_providers?, text?}` and answers 200 `{provider, model, effort, runtime, tier, decision_id}` for the first candidate that is not cooling, whose runtime is in `runtimes` (`claude` for Anthropic, `codex` for OpenAI; both when absent) and whose provider is not in `avoid_providers`. With `text` and the classifier `on`, the tier comes from R10 and R11. No such candidate gets 503 with `retry_after` in seconds when a cooldown is the cause; an unknown profile or a wrong body, a `project` that is not a project name as the header takes it (letters, digits, `.`, `_`, `-`, at most 64) included, gets 400.
14. R14: `POST /v1/route/report` with the proxy key takes `{provider, outcome, reset_at?}`, where `outcome` is `usage-limit` or `signed-out`, puts that subscription in the cooldown of R5 and answers 204. `reset_at` is an ISO 8601 time or epoch seconds and takes the place of `Retry-After`; one in the past adds no cooldown. A wrong body, a malformed `reset_at` included, gets 400.
15. R15: Every routed request and every `/v1/route` answer logs one line `route profile=<p> tier=<t> model=<m> skipped=<list>` with no prompt text, and the usage journal entry of every attempt of an `auto` call carries its `profile`, its `tier` and, when candidates were passed over before it, their models in order as `skipped`. A request that no candidate was tried for writes no entry. The `usage project=… model=… in=… out=…` line keeps its format.
16. R16: `router.json` can limit a project to a list of providers (`projects: {<name>: {providers: [...]}}`). The project of an `auto` request is its `x-cpx-project` header, and of a `/v1/route` request its `project` field, else that header. For such a project an `auto` request, a `/v1/route` answer and the classifier never use a candidate of a provider outside the list. When the list leaves no candidate, the client gets 503 with no `Retry-After`, and nothing is sent upstream. Explicit model names are not limited.
17. R17: For an `auto` request with `stream: true` sent to a Claude candidate, the proxy writes nothing to the client until the first content of the answer (text, a tool call or the end of the message). An `error` event of the stream before it is a failure of that candidate: `rate_limit_error` counts as 429, `authentication_error` as 401, `permission_error` as 403, `overloaded_error` as 529, `api_error` and an unknown type as 500, `not_found_error` as 404, `request_too_large` as 413, and `invalid_request_error` as 400. A cut of the stream before the first content counts as a network error. It then goes through R3, R5 and R6 like a failed status; the client that gets it gets that status and the error's text. Requests that name a model keep today's stream.
18. R18: A Claude candidate with an effort is sent with `output_config.effort` set to it; a client's own `reasoning_effort` takes its place when it is `low`, `medium`, `high`, `xhigh` or `max`. When the upstream answers 400 and its error names `effort` or `output_config`, the same request is sent once more to the same candidate without the effort, and the log says `route effort-dropped model=<m>`.
19. R19: Every call of the classifier writes one usage journal entry of its own: the project the request is counted for (R16), the classifier's model, its tokens, `classifier` set to the mode (`shadow` or `on`), the `profile` that was asked for, the `tier` its rating selects and the `rating` itself (`complexity`, `risk`). An answer that is not a valid rating has no `rating` and the tier `standard`; a failed or timed out call is an entry with `ok: false` and neither. The entry holds no prompt text. Like every other call it writes a span, and a `usage` line when it succeeds. No upstream error text reaches the entry, the log or the span.
20. R20: `/dashboard/api/usage` adds `routing`, one row per profile, tier and model with its calls, errors, tokens and the number of calls that came after a skipped candidate, and `classifier`, one row per profile and mode with its calls, errors, tokens, `high` ratings and `unrated` answers. The classifier's calls are in the totals and in the table by project and model, and not in `routing`. The page shows both tables when they have rows, and the route of each recent call. Entries written before this change stay readable.

## Acceptance criteria

- R1: `it("R1 sends an auto request to the first available candidate")` (`tests/router.test.ts`): an Anthropic and an OpenAI first candidate, the body sent upstream, the effort.
- R2: `it("R2 refuses an unknown profile")` (`tests/router.test.ts`).
- R3: `it("R3 tries the next candidate on a failure before the answer")` (`tests/router.test.ts`): 429, 401, 503, a network error, and a 400 that is returned at once.
- R4: `it("R4 never switches after the answer started")` (`tests/router.test.ts`): a stream that fails after its first chunk.
- R5: `it("R5 a limit puts the subscription in a cooldown")` (`tests/router.test.ts`): `Retry-After`, a usage limit without it, another 429, a sign-in failure, a 429 on `/v1/responses` and on the passthrough, an explicit model during a cooldown, the end of a cooldown on a fake clock; `it("R5 a refused model or permission does not cool the subscription")`: a "usage credits" 429 and a 403 move the request on and leave Claude out of any cooldown.
- R6: `it("R6 answers when no candidate can take the request")` (`tests/router.test.ts`): every candidate failed, every one cooling, and one cooling with the rest failed.
- R7: `it("R7 explicit models and aliases keep their upstream")` (`tests/router.test.ts`): a model name and an alias of each subscription, with a profile configured that names the other subscription; `tests/consumer-contracts.test.ts` passes unchanged.
- R8: `it("R8 reads profiles from router.json and marks a bad file invalid")` (`tests/router-config.test.ts`): a missing file, a valid one, each kind of bad file marked invalid; `it("R8 a bad router.json stops routing until it is fixed")` (`tests/router-config.test.ts`): `auto` and `/v1/route` get 503 with nothing sent, an explicit model still works.
- R9: `it("R9 lists the profiles as models")` (`tests/router.test.ts`).
- R10: `it("R10 a high rating selects the high list")` (`tests/router-classifier.test.ts`): the text sent to the classifier, its limit, both kinds of high.
- R11: `it("R11 the classifier never lowers the tier")` (`tests/router-classifier.test.ts`): a failure, a slow answer on a fake clock, unknown values, a profile without a high list, the classify profile in a cooldown.
- R12: `it("R12 the classifier modes")` (`tests/router-classifier.test.ts`): `shadow` does not delay the request, `off` never calls it, the default, a `classify` request never rated.
- R13: `it("R13 tells an agent runtime what to start")` (`tests/route-endpoint.test.ts`): runtimes, avoided providers, a cooldown, the tier with text, 503, 400 for a wrong body and a wrong `project`, no key.
- R14: `it("R14 takes a limit reported by a runtime")` (`tests/route-endpoint.test.ts`): ISO and epoch `reset_at`, one in the past, a malformed one.
- R15: `it("R15 logs the route without prompt text")` and `it("R15 the journal entry carries the route")` (`tests/router.test.ts`): a first candidate, one after a failure, one after a cooldown, a lost Claude sign-in, no candidate tried, an explicit model.
- R16: `it("R16 a project stays on its providers")` (`tests/router.test.ts`): an `auto` request, a `/v1/route` answer with the field and with the header, the classifier, no candidate left, an explicit model.
- R17: `it("R17 an error in a Claude stream before content falls back")` (`tests/router-stream.test.ts`): an `overloaded_error` and a `rate_limit_error` before content go to the next candidate (the second one also cools Anthropic), nothing of the first answer reaches the client, an `invalid_request_error` goes back as 400, the last candidate's error reaches the client with its status, an error after the first content ends the answer as today, an explicit model's stream is unchanged; `it("R17 a network failure inside a held Claude stream falls back")`.
- R18: `it("R18 a Claude candidate gets the profile's effort")` (`tests/router-stream.test.ts`): `output_config.effort` from the candidate, the client's `reasoning_effort` in its place, an unknown client value ignored, no field for a candidate without effort or for an explicit model, one resend without the effort on a 400 that names it, no resend on another 400.
- R19: `it("R19 the classifier's call has its own journal entry")` (`tests/router-classifier.test.ts`): both modes, both subscriptions, an unusable answer, a refused call, a timeout of the call and of its sign-in, the project of a `/v1/route` body, no prompt text.
- R20: `it("R20 the dashboard sums up the routing")` (`tests/dashboard.test.ts`): the rows, the totals, an entry without a tier.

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

The Claude stream translator (`writeOpenAiStream`) gets a mode for routed requests: it reads the upstream events without writing until the first content, and returns a stream `error` met before it instead of writing the 200. The OpenAI path already writes nothing before its first frame. Without the mode, the stream is written as today.

The shipped profiles carry the role matrix of 2026-12-22 (this repository's copy is `.github/scripts/models.json`) as ordered lists: the first candidate is the role's model, the second is the role's fallback there, or the other subscription's strongest model when the role had none. `simple` and `classify` have no role; they pair the cheapest model of each subscription:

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

The effort reaches an OpenAI model as `reasoning_effort` and a Claude model as `output_config.effort` (the Messages API field, values `low` to `max`). `/v1/route` returns it for the runtime to use.

A classifier answer in `shadow` arrives after the request was sent; the proxy logs it as `route-shadow profile=<p> would=<tier>`, keeps it in the journal (R19) and does not route by it.

## Decisions by default

- The scope of a cooldown is the whole subscription, because the ChatGPT plan has one limit per account and the Claude session's limits are not reported per model.
- Cooldowns live in memory: a restart of the proxy forgets them, and the first request after it learns again.
- A request that names a model is sent during a cooldown, because its client chose that model and may know better than the proxy.
- The classifier sees only the last user message, because it is the request and the history would cost tokens on every call.
- The default mode of the classifier is `shadow`, so its ratings can be compared with real outcomes before it changes routing.
- A `router.json` that exists but is wrong stops routing instead of the proxy, so consumers that name a model keep working while a project's provider limit can never be lost to a typo.
- A 403 and a Claude "usage credits" 429 refuse one model or resource, so they move the request on without taking the subscription out.
- A stream error of an unknown type counts as 500, so it falls back: a new kind of overload should not reach the client while another candidate could answer.

## Out of scope

- New providers (DeepSeek, OpenRouter) and budgets: stage 3.
- Ratings of models and evals: stages 4 to 6.
- `auto` on `/v1/responses` and the passthrough: agent runtimes use `/v1/route` instead.
- Moving hub's roles to profiles: [gavrilovdm/hub#317](https://github.com/gavrilovdm/hub/issues/317).

## Risks and flagged concerns

- **The classifier spends a subscription.** Every `auto` request outside `off` costs one Haiku call, or a gpt-6-luna call when Claude is cooling. The log names each one.
- **Latency.** In `on` the request waits for the classifier, up to 5 seconds.
- **A coarse cooldown.** A limit of one Claude model skips every Claude candidate for its duration.
- **The effort on the Claude Code session.** The Messages API documents `output_config.effort` for every Claude model the profiles name; whether the Claude Code session accepts it is not verified. R18 resends without it on a 400 that names it, so the worst case is one extra call and the old behaviour.
- **A later first byte on Claude streams.** A routed Claude stream sends its headers with the first content instead of at once; a client with a short timeout before the first byte waits as long as for the first token.
- **A rating from untrusted text.** The text of a request, such as a PR under review, can try to steer the classifier. R11 only lets it raise the tier, so the worst case is a stronger model than needed.

## Open questions

- none

## Amendments

- 2026-12-26, from the review of the spec PR #36 (nits): R8 also counts as a wrong shape an unknown top-level key and a project name that the `x-cpx-project` header could never carry. R17 maps `billing_error` to 402 and `conflict_error` to 409, so inside a stream they go back to the client as in R3. In R5 a Claude 429 with `anthropic-ratelimit-unified-status: rejected` is a usage limit even when its text says "usage credits". The R8 test is named `R8 reads profiles from router.json and marks a bad file invalid`.
- 2026-12-27, from the owner's live check on PR #37 and his decision to fix it before the merge: the ChatGPT plan does not have one limit per account. On one sign-in `gpt-6.2-sol` and `gpt-6.3-astra` answered 429 `subscription_sharing_usage_limit_exceeded` while `gpt-6-luna` answered 200. So, in place of the subscription-wide cooldown of R5 and its default "the scope of a cooldown is the whole subscription": a 429 puts in a cooldown only the model that answered it, by its upstream name, for the same time as before. A Claude 429 with `anthropic-ratelimit-unified-status: rejected` is the account's limit and still cools the whole Claude subscription, and so does a 429 on a path where the proxy does not read the model (the Anthropic passthrough). A 401 and a lost sign-in still cool the subscription. A cooling model is skipped as a cooling subscription was (R1, R6, R11, R13), and `Retry-After` counts until the earliest of their cooldowns ends. R14 takes an optional `model` (a non-empty name): a `usage-limit` with it cools that model, without it the subscription; `signed-out` always cools the subscription. Tests: `it("R5 a 429 cools the model that answered it")` (`tests/router.test.ts`) and the `model` cases of R14. The risk "a coarse cooldown" now holds only for an account limit of Claude.
- 2026-12-28, from the owner's words "Close them and finish the journal" (translated from Russian), for the open points of #32 and #33: R15 adds `tier` and `skipped` to the journal entry of an `auto` call; the new R19 gives the classifier's call its own entry with its tokens and rating; the new R20 shows both on the dashboard. Where R12 says that a `shadow` rating is only logged, it is now also in the classifier's journal entry (R19); it still does not route the request. The cost of a rating is counted in tokens, as everywhere on the dashboard: the proxy knows no prices.
