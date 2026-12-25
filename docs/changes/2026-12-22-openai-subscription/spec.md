# Spec: Projects behind the proxy can use the ChatGPT subscription

Intent: [intent.md](intent.md)
Status: accepted

OpenAI documentation this spec relies on:

- [sign-in](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) and [sessions](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)
- [requests to models](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
- [preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
- [errors](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)

## Requirements

### Sign-in and session

1. R1: `llm-proxy openai login` opens the browser on the OpenAI sign-in page and accepts the response at `http://127.0.0.1:<port>/auth/callback`. The first sign-in uses `client_id=dynamic_agent_client`, the following ones use the `client_id` issued at the first sign-in. The machine identifier `ext_agent_host_id` is created once and does not change.
2. R2: the session is saved only if the ID token's signature, issuer, audience, expiry and `nonce` are valid, and on a repeated sign-in the account matches too. Otherwise the command ends with an error, and the previous session stays in place.
3. R3: if the user did not grant the `chatgpt.tokens.use.direct` permission, the sign-in ends with an error that names this permission.
4. R4: the session is stored in `~/.llm-proxy/openai.json` with permissions `0600`. OpenAI tokens do not get into logs, spans or responses to clients, and the `cpx_` key does not go to OpenAI.
5. R5: the proxy refreshes the access token before it expires. Concurrent requests cause one refresh, and the new refresh token replaces the old one.
6. R6: if OpenAI has permanently rejected the refresh token, the proxy clears the tokens, keeps the `client_id` and answers 401 with the sign-in command. A temporary network failure or a `5xx` response does not clear the tokens.
7. R7: `llm-proxy openai logout` revokes the session at OpenAI and clears the tokens. If the revocation failed, the tokens are cleared anyway, and the command says that the revocation is not confirmed.
8. R8: signing in and out take effect on an already running proxy without a restart.
9. R9: `llm-proxy status` shows both subscriptions: whether there is a session and when the token expires. The existing fields of `status --json` are kept.
10. R10: the proxy starts if there is at least one session. A request to a model without a session gets 401 with the sign-in command for the needed subscription, while the other subscription keeps working. With neither session, the proxy does not start.

### Chat

11. R11: a request to `/v1/chat/completions` with a `gpt-*` model or its alias goes to `https://api.openai.com/v1/responses` with `store: false` and `stream: true`. All other models go to Anthropic as before.
12. R12: the response comes in the Chat Completions format both with streaming and without it: text, `finish_reason`, `usage`, the requested model name. Streaming passes the text on as it arrives.
13. R13: the conversation history is passed in full. `system` and `developer` messages become instructions, `image_url` images reach the model.
14. R14: tool calls work in both directions: `tools`, all variants of `tool_choice`, `tool_calls` in the response and `role: tool` results in the next request. The tool names on the client's side do not change.
15. R15: `response_format` with `json_schema` and `json_object` returns JSON in `message.content`.
16. R16: parameters this access does not accept are dropped, and the request goes through. The names of the dropped parameters are written to the log without their values.
17. R17: `web_search_options` in chat turns on OpenAI's web search; the links come in `message.annotations`, and with streaming in `delta.annotations`.

### `/v1/responses`

18. R18: `/v1/responses` accepts `gpt-*` models and returns the response in the native format: events with `stream: true` and a complete object without streaming. Functions and `web_search` work, the function names on the client's side do not change.
19. R19: `previous_response_id`, `conversation` and `background: true`, as well as a model that does not belong to OpenAI, give a 400 response with an explanation on `/v1/responses` and do not reach OpenAI.

### Errors, models, accounting

20. R20: an exhausted limit gives 429 with a link to `https://chatgpt.com/settings/usage`. The proxy does not repeat the request and does not switch the subscription. Other OpenAI errors keep their status, code and text.
21. R21: an error that comes before the first chunk of the response is returned with a regular HTTP status even with `stream: true`. An error after the first chunk comes as an event with an `error` field, and the stream does not pretend to be successful.
22. R22: if the client has closed the connection, the proxy stops the request to OpenAI.
23. R23: `/v1/models` combines the models of both subscriptions and the aliases. An unavailable subscription does not prevent seeing the models of the other one.
24. R24: every `gpt-*` call through chat or `/v1/responses` gets into the dashboard journal and into the `usage project=… model=…` line. Tokens from the cache are counted separately from `in`. In the span `gen_ai.provider.name` equals `openai`.
25. R25: the dashboard has a "Manage usage" link to ChatGPT's usage settings.
26. R26: `AGENT_SETUP.md` and `README.md` describe the sign-in, the models, connecting a project, the limit shared with the owner, what the access is meant for and the sign-in on a server.

## Acceptance criteria

- R1: `it("R1 registers once and reuses the issued client id")` (`tests/openai-login.test.ts`): parameters of the sign-in address at the first and the second sign-in.
- R2: `it("R2 rejects an ID token that fails validation")` (`tests/openai-login.test.ts`): one case per check, the session file did not change.
- R3: `it("R3 names the missing plan scope")` (`tests/openai-login.test.ts`): a response without the permission, there is no session.
- R4: `it("R4 keeps OpenAI tokens private")` (`tests/openai-session.test.ts`): the file's permissions; no tokens in the logs and the response; no `cpx_` in the request to the OpenAI stub.
- R5: `it("R5 refreshes once for concurrent requests")` (`tests/openai-session.test.ts`): one request for a token, the new refresh token is on disk.
- R6: `it("R6 clears tokens only on a terminal refresh error")` (`tests/openai-session.test.ts`): `invalid_grant` against `503`.
- R7: `it("R7 revokes on logout and says when it could not")` (`tests/openai-login.test.ts`): success and a network failure.
- R8: `it("R8 picks up login and logout without a restart")` (`tests/openai-session.test.ts`): the file changes between two requests.
- R9: `it("R9 reports both subscriptions")` (`tests/status.test.ts`): the new fields are there, the existing ones are in place.
- R10: `it("R10 serves one subscription without the other")` (`tests/openai-proxy.test.ts`): one request to each subscription with a single session, and the refusal to start without sessions.
- R11: `it("R11 routes gpt models to OpenAI and the rest to Anthropic")` (`tests/openai-proxy.test.ts`): the address and the request body.
- R12: `it("R12 answers in chat completions format")` (`tests/openai-proxy.test.ts`): both modes, the first chunk arrives before the end of the response.
- R13: `it("R13 sends the whole conversation with instructions and images")` (`tests/openai-chat.test.ts`): the request body.
- R14: `it("R14 round-trips tool calls under the client's names")` (`tests/openai-chat.test.ts`): the request, the response and the next turn, every variant of `tool_choice`.
- R15: `it("R15 returns JSON for response_format")` (`tests/openai-chat.test.ts`): both formats.
- R16: `it("R16 drops unsupported parameters and logs their names")` (`tests/openai-chat.test.ts`): the request body and the log line.
- R17: `it("R17 maps web_search_options and returns citations")` (`tests/openai-chat.test.ts`): the request and `annotations` in both modes.
- R18: `it("R18 serves the native responses format")` (`tests/openai-responses.test.ts`): the stream, the complete object, the function name.
- R19: `it("R19 refuses stateful and non-gpt requests")` (`tests/openai-responses.test.ts`): 400, there are no requests to OpenAI.
- R20: `it("R20 reports the plan limit as 429 without retrying")` (`tests/openai-proxy.test.ts`): one request to OpenAI, none to Anthropic.
- R21: `it("R21 surfaces failures before and after the first chunk")` (`tests/openai-proxy.test.ts`): both cases.
- R22: `it("R22 aborts upstream when the client leaves")` (`tests/openai-proxy.test.ts`): the abort signal on the stub.
- R23: `it("R23 merges both model lists and survives one failing")` (`tests/openai-proxy.test.ts`): three cases.
- R24: `it("R24 records gpt calls in the journal, log and span")` (`tests/openai-proxy.test.ts`): the entry, the log line and the attribute, for chat and `/v1/responses`.
- R25: `it("R25 links to ChatGPT usage settings")` (`tests/dashboard.test.ts`): the link on the page.
- R26: `it("R26 documents the ChatGPT plan setup")` (`tests/docs.test.ts`): both files have the sign-in command, `AGENT_SETUP.md` has a link to OpenAI's terms.

Besides the tests, a live check is needed after the owner signs in and before the code is merged: chat, streaming, a function with a forced `tool_choice`, a JSON schema, an image, web search and `/v1/responses`. The result is written in the PR.

## Tests this change rewrites

- none

`tests/consumer-contracts.test.ts`, `tests/proxy.test.ts` and `tests/telemetry.test.ts` stay without edits and prove that the path to Claude has not changed.

## Design

**Choosing the subscription.** Only the model name decides the subscription, by one rule in one place. Each subscription has its own token source and its own address. The common entry stays the same: checking the `cpx_` key, the project name, the journal, the span.

**Sign-in.** OAuth with PKCE at OpenAI's addresses from [their description](https://auth.openai.com/.well-known/openid-configuration). The existing response receiver gets a configurable path and host name: OpenAI requires `127.0.0.1`, Anthropic requires `localhost`. The ID token's signature (RS256) is checked with Node's own means against OpenAI's public keys, there are no new dependencies.

**Storage.** The `openai.json` file holds the machine identifier, the issued `client_id`, the account, the tokens, the permissions and the expiry. Writes are atomic, as for `credentials.json`. Signing out clears the tokens and leaves the identifiers, so the next sign-in does not create a new application in the ChatGPT settings. The proxy checks the file at every request, so signing in and out is visible at once.

**Chat.** The request is translated from Chat Completions into Responses, and the event stream is translated back. OpenAI always answers with a stream here, so a response without streaming is assembled from it. Only the `response.completed` event counts as success; `response.incomplete` gives the `finish_reason` `length` or `content_filter`.

**Tools.** This access asks to [group functions into a namespace](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations). The proxy wraps the client's functions in one service namespace and removes it from the response. The proxy does not touch a namespace that the client sent itself.

**`/v1/responses`.** The body hardly changes: the proxy sets `store` and `stream`, turns a string `input` into a list and the `system` role into `developer`, removes unsupported fields and wraps the functions.

**Errors.** The HTTP headers are sent to the client after the first event with content, so an early failure keeps its real status. The error format: `{"error": {"message", "type", "code"}}`.

**Aliases.** `cpxastra` → `gpt-6.3-astra`, `cpxsol` → `gpt-6.2-sol`, `cpxluna` → `gpt-6-luna`. The names are taken from the Codex model list on this machine; whether they are available through the new sign-in is `unverified` and is checked by the first request for the model list.

## Decisions by default

- How the proxy recognises OpenAI models → by the name starting with `gpt-`, because the model list changes, and requesting it on every call would add a delay and a point of failure.
- Commands → `openai login` and `openai logout`, because `login` is already taken by the sign-in to Anthropic and its meaning must not change.
- Aliases → one per model line, because Cursor intercepts the names it knows, and Claude already has `cpx*`.
- Unsupported parameters → dropped, because the proxy already drops `temperature` for Claude 5, and many clients always send it.
- `previous_response_id` → an error, not dropping, because without it the model would silently lose the context.
- Fallback import of the session from Codex → not done, because the intent requires the official access.
- `npm start` → imports the Claude Code session only if there is no session at all, because otherwise a proxy with only the ChatGPT subscription would not start with this command.
- Sign-in on a server → through an SSH tunnel to the sign-in port, because the server then has its own session and its own identifier, and the Mac and the server do not take the refresh token away from each other.

## Out of scope

- Automatic switching between subscriptions.
- Separate keys or limits per project.
- `/v1/responses` for Claude models, and WebSocket.
- Several ChatGPT accounts at the same time.
- Image generation, file search, Code Interpreter, audio and embeddings: the first four [are not supported by this access](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations), embeddings go to a different address.
- Moving projects to `gpt-*`.

## Risks and flagged concerns

- **The access is in preview.** OpenAI may change the terms or the format. OpenAI's rules are gathered in separate modules, the path to Claude does not depend on them. No decision is needed.
- **Functions in a namespace.** The documentation does not describe how this access responds to a forced `tool_choice` for a function inside a namespace: `unverified`. It is checked live right after the sign-in, before the rest of the tools code. If it does not work, the implementer will come back with options, and the owner decides.
- **No limit on the response length.** `max_output_tokens` is not accepted, so the client's `max_tokens` has no effect for `gpt-*`, and a long response spends more of the limit. This is described in `AGENT_SETUP.md`.
- **A shared key.** The `cpx_` key now opens both subscriptions. A leak of the key together with a public address will cause ChatGPT usage too. `AGENT_SETUP.md` already forbids opening the port to the outside and printing the key. The owner can set a weekly limit for the application in the ChatGPT settings.
- **Projects with outside users.** The owner allowed all projects. OpenAI describes this access for open-source and locally run applications, and for paid and remotely hosted ones it asks for [an application form](https://openai.com/form/sign-in-with-chatgpt-interest/). The instructions warn about this; the choice of the model in each project stays with the owner.
- **A second recipient of the data.** The prompts of a project that moved to `gpt-*` go to OpenAI. There is no move without changing the model in the project.

## Open questions

- none

## Amendments

- none
