# Plan: A router picks an available model for a task profile

Spec: [spec.md](spec.md)

## Files

- `src/router/profiles.ts` — shipped profiles, `router.json`, the classifier mode, the provider list of a project (R8, R12, R16)
- `src/router/cooldowns.ts` — the cooldown of each subscription and of each model on an injected clock, none for a refused model (R5, R14)
- `src/router/router.ts` — profile lookup, tiers, the choice of a candidate, the providers a project allows, the route log line (R1, R10, R11, R12, R15, R16)
- `src/router/classifier.ts` — the rating request, its parsing and the tier (R10, R11)
- `src/router/routes.ts` — `/v1/route` and `/v1/route/report` (R13, R14, R16)
- `src/proxy/server.ts` — `auto/<profile>` chat requests, the attempts and their fallback hook, cooldowns from every 429 and sign-in failure, the routes, the profiles in the model list, stream errors before content, the effort for Claude and its resend (R1, R2, R3, R4, R5, R6, R7, R9, R13, R14, R15, R16, R17, R18)
- `src/proxy/openai-adapter.ts` — the Claude stream held until its first content for routed requests, the client's `reasoning_effort` in the request type (R17, R18)
- `src/cli.ts` — `start` reads `~/.llm-proxy/router.json` (R8)
- `src/proxy/headers.ts` — the project name check that `/v1/route` shares with the header (R13)
- `src/openai/forward.ts` — the fallback hook and cooldowns on the OpenAI call path (R3, R4, R5)
- `src/proxy/call-record.ts`, `src/proxy/telemetry.ts`, `src/ports.ts` — the profile, tier and skipped models in the usage journal entry, the classifier's own entry (R15, R19)
- `tests/router.test.ts`, `tests/router-config.test.ts`, `tests/router-classifier.test.ts`, `tests/route-endpoint.test.ts`, `tests/router-stream.test.ts`, `tests/support/router.ts`, `tests/support/openai-proxy.ts` — the tests below and their stubs
- `tests/openai-proxy.test.ts` — the model list test that R9 rewrites
- `src/dashboard/aggregate.ts`, `src/dashboard/page.ts` — the routing and classifier tables, the route of a recent call (R20)
- `tests/dashboard.test.ts` — the summary and the API (R20)
- `README.md`, `AGENTS.md` — profiles, fallback, the classifier, the routes
- `package.json`, `package-lock.json` — version 0.8.0, then 0.9.0 with the amendment of 2026-12-28
- `docs/changes/2026-12-26-model-router/*.md` — these artifacts

## Order of work

1. Profiles, cooldowns and the router core, with their tests.
2. The fallback hook in both call paths; explicit models keep their path when no hook is given.
3. `auto/<profile>` in the server, then the classifier, then the routes.
4. The held Claude stream and the effort for Claude.
5. The amendment of 2026-12-28: the journal fields, the classifier's entry, the dashboard.
6. Documentation and the version. The whole test suite, `tests/consumer-contracts.test.ts` unchanged.

## Tests that prove it

- `tests/router.test.ts` → R1, R2, R3, R4, R5, R6, R7, R9, R15, R16
- `tests/router-config.test.ts` → R8
- `tests/router-classifier.test.ts` → R10, R11, R12, R19
- `tests/route-endpoint.test.ts` → R13, R14
- `tests/router-stream.test.ts` → R17, R18
- `tests/dashboard.test.ts` → R20
- `tests/consumer-contracts.test.ts` passes unchanged (R7)

## Riskiest step

The fallback hook in `forwardCall` and `forwardOpenAiChatCompletion`: every consumer passes through them. Without a hook both behave as before, and the hook is consulted only while no header has been sent.

## Rejected options

- A classifier that names the model — it would need to learn every new model and price, and a request could pick its own handling
- Switching inside `/v1/responses` or the Anthropic passthrough — Codex and Claude Code keep tools and state that another provider cannot continue
- Cooldowns on disk — a stale file could keep a subscription out after its limit reset

## Departures

- Cooldowns are kept per model for a 429, as the spec's amendment of 2026-12-27 records; the rest of the plan is unchanged.
- The journal fields of the route, the classifier's own entry and the dashboard tables came after the release, with the spec's amendment of 2026-12-28 (R15, R19, R20).
