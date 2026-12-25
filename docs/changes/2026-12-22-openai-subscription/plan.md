# Plan: Projects behind the proxy can use the ChatGPT subscription

Spec: [spec.md](spec.md)

## Files

The new OpenAI code lives apart from the path to Claude:

- `src/openai/session-file.ts` — the `openai.json` file: machine identifier, `client_id`, account, tokens; clearing the tokens without losing the identifiers
- `src/openai/id-token.ts` — checking the ID token against OpenAI's public keys
- `src/openai/login.ts` — signing in, and signing out with revocation of the session
- `src/openai/token-provider.ts` — a valid token: reading the file at every request, one refresh for all
- `src/openai/models.ts` — the "this model belongs to OpenAI" rule, aliases, the model list
- `src/openai/tools.ts` — functions into the service namespace and back, `tool_choice`
- `src/openai/chat-request.ts` — Chat Completions → Responses, dropping parameters
- `src/openai/chat-response.ts` — Responses events → Chat Completions, the stream and the complete response
- `src/openai/responses-request.ts` — preparing the native `/v1/responses` request and the 400 refusals
- `src/openai/events.ts` — parsing the event stream and the outcome of a call: usage, error, completion
- `src/openai/forward.ts` — sending the request, early and late errors, aborting when the client leaves

Existing files that change:

- `src/proxy/server.ts` — choosing the subscription by the model, the `/v1/responses` route, the combined model list
- `src/proxy/call-record.ts` — a new file: the journal, the `usage` line and the span of one call, moved out of `server.ts` for both subscriptions
- `src/proxy/telemetry.ts` — the provider name comes as a parameter
- `src/auth/loopback.ts` — the path and the host name are configurable, the caller also gets the other parameters of the response
- `src/startup.ts` — a new file: which sessions there are and whether the proxy can start
- `src/status.ts` — a new file: the `status` report, moved out of `cli.ts`
- `src/cli.ts` — `openai login`, `openai logout`, starting with one subscription
- `src/ports.ts` — types of the second subscription
- `src/dashboard/page.ts` — the "Manage usage" link
- `scripts/up.sh` — importing the Claude Code session only if there is no session at all
- `README.md`, `AGENT_SETUP.md`, `AGENTS.md` — sign-in, models, connecting, limitations, structure
- `package.json`, `package-lock.json` — version 0.6.0

Tests:

- `tests/support/openai.ts` — the OpenAI stub: keys, tokens, the event stream
- `tests/openai-login.test.ts`, `tests/openai-session.test.ts`, `tests/openai-chat.test.ts`, `tests/openai-responses.test.ts`, `tests/openai-proxy.test.ts`, `tests/status.test.ts`, `tests/docs.test.ts`
- `tests/dashboard.test.ts` — a new test of the link

Artifacts:

- `docs/changes/2026-12-22-openai-subscription/plan.md` — this plan

## Order of work

Each step starts with tests that fail at first and ends with green `npm test` and `npm run typecheck`.

1. Sign-in, storage, refresh and sign-out: R1–R8 on the stub. The `openai login` and `openai logout` commands already work.
2. The owner runs `openai login` once. We do not touch the proxy on port 8787 meanwhile.
3. A live check of the unknowns from the spec with short requests: the model list, a function in a namespace, a forced `tool_choice`, `json_schema`, web search. The shapes of the responses become the stub's data. If a forced `tool_choice` does not work, I stop and go to the owner.
4. Chat: the request, the response, streaming, tools, JSON, web search.
5. `/v1/responses`.
6. Routing in the server, errors, aborting, the model list, usage accounting.
7. Starting with one subscription, `status`, `up.sh`, the dashboard.
8. Documentation and the version.
9. A live check of the whole list from the spec on a separate port, a check by the `verifier` subagent, the PR.
10. After the merge: update the service on the Mac with the `update` command and check that a request to Claude and a request to `cpxsol` answer. The restart will briefly interrupt all projects, so the owner chooses the moment.

## Tests that prove it

- `tests/openai-login.test.ts` → R1, R2, R3, R7
- `tests/openai-session.test.ts` → R4, R5, R6, R8
- `tests/status.test.ts` → R9
- `tests/openai-proxy.test.ts` → R10, R11, R12, R20, R21, R22, R23, R24
- `tests/openai-chat.test.ts` → R13, R14, R15, R16, R17
- `tests/openai-responses.test.ts` → R18, R19
- `tests/dashboard.test.ts` → R25
- `tests/docs.test.ts` → R26
- `tests/consumer-contracts.test.ts`, `tests/proxy.test.ts`, `tests/telemetry.test.ts` without edits → the path to Claude is the same
- the live check from the spec → what the stub cannot prove

## Riskiest step

Step 6. Now the server first takes the Claude token and then reads the request body. To choose the subscription by the model, the order changes, and a mistake here will break all five projects. We will notice it by the contract tests: they must pass without a single edit. Usage accounting is moved to a separate file before OpenAI is added, in a separate commit with green tests.

The second risk is step 3: the documentation does not describe a forced call of a function in a namespace. That is why it comes before the tools code.

## Rejected options

- The internal Codex address `chatgpt.com/backend-api` — OpenAI's documentation directly asks not to use it
- Importing `~/.codex/auth.json` — it is another application's session, and a shared refresh token would sign one of the sides out
- The `openai` package as a dependency — only one POST and event parsing are needed, which the proxy can already do
- A JWT library — there is one algorithm, RS256, and `node:crypto` checks it
- A common provider interface for Claude and OpenAI — the formats of requests, errors and events differ, only usage accounting and the key check stay common
- Extending `RefreshingTokenProvider` — it keeps the session in memory and shares it with the Keychain, while here the file must be read at every request

## Departures

- `src/openai/endpoints.ts`, `src/openai/oauth.ts` — OpenAI's addresses and the token request are moved out separately: sign-in, refresh and sign-out all use them
- `src/openai/failure.ts` — one shape of an OpenAI error: status, code, text; needed by chat, `/v1/responses` and the stream
- `src/openai/stream.ts` — sending the request and waiting for the first event with content, moved out of `forward.ts`
- `src/openai/native-response.ts` — the reverse translation of `/v1/responses`: function names, assembling the complete object
- `tests/support/openai-proxy.ts` — starting the proxy with the stub for three test files
- `src/ports.ts` did not change: the second subscription uses the existing `TokenProvider`
- OpenAI does not find a forced `tool_choice` by name in a namespace (live check). The behaviour for the client is kept without going to the owner: the proxy sends only the named function and `tool_choice: required`, which works live on `gpt-6-luna`, `gpt-6.2-sol` and `gpt-6.3-astra`
