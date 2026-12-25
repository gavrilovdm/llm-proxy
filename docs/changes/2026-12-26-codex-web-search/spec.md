# Spec: Codex can search the web through the proxy

Intent: [intent.md](intent.md)
Status: draft

## Requirements

1. R1: `POST /v1/alpha/search` and `POST /alpha/search` with a `gpt-*` model or its alias run the `commands` of the request with OpenAI's web search and answer 200 with `{"output": "<text>"}`.
2. R2: The proxy sends one request to `/v1/responses` with only the hosted `web_search` tool, which the model must use. The conversation in `input` and the client's `id` are not sent.
3. R3: `settings.external_web_access` reaches the tool when it is a boolean, so a client that asks for cached results does not get live ones.
4. R4: A request without a non-empty `commands` object, or with a model that is not `gpt-*`, gets 400 and nothing is sent to OpenAI.
5. R5: Errors, the plan limit and usage accounting are the same as for `/v1/responses`: 429 with the link to the usage page, 401 with the sign-in command, one usage record per search.

## Acceptance criteria

- R1: `it("R1 answers a Codex search with the text found")` (`tests/openai-search.test.ts`): the captured request of Codex on both paths, with a model name and an alias.
- R2: `it("R2 sends only the commands to the hosted search")` (`tests/openai-search.test.ts`): the whole body sent to OpenAI, without the text of the conversation.
- R3: `it("R3 keeps cached search cached")` (`tests/openai-search.test.ts`): the tool with `true`, `false` and no setting.
- R4: `it("R4 refuses a search it cannot run")` (`tests/openai-search.test.ts`): no commands, empty commands, a list, a Claude model; no request goes out.
- R5: `it("R5 reports the plan limit and records usage")` (`tests/openai-search.test.ts`): a 429 and a success with their records.

## Tests this change rewrites

- none

## Design

A new module turns the search request into a Responses request: the commands as JSON input, instructions that make the model a search backend, low effort, the `web_search` tool, `tool_choice: required`. The existing call path sends it, reads the stream, handles errors and records usage. The answer is the text of the response.

Codex sends `{id, model, input, commands, settings, max_output_tokens}` and reads `output` as text. This was captured from Codex 0.180.0-alpha.5.1 on 2026-12-26. The format is not documented by OpenAI and is called alpha, so a later Codex can change it.

A trial with a temporary server in front of the proxy, on the same day: Codex found a release with its date and source, and read a given page. One search took 6 to 14 seconds and 8 to 17 thousand input tokens.

## Decisions by default

- Translate into `/v1/responses` rather than pass the request to `api.openai.com/v1/alpha/search`, because only the Responses API is part of the [official access](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations).
- Leave the conversation out, because the commands hold the query and the history would cost tokens in every search.
- `max_output_tokens` is ignored, because this access refuses it. The instructions pass on `response_length`.
- Pages are named by URL, not by the short ids of Codex's own search. Codex accepts a URL wherever it accepts an id.

## Out of scope

- Screenshots of PDF pages and image results: the answer says what could not be done.
- Search for Claude models on this path.

## Risks and flagged concerns

- **Cost.** Every search is one more model call on the ChatGPT plan. The dashboard counts it under the model of the request.
- **Text from the web.** A page can hold instructions for the agent. The search model is told to treat pages as data, which lowers the risk but does not remove it. The agent's own sandbox stays the real limit, as with a direct sign-in.
- **A later Codex.** If the format changes, searches fail with 400 or an unreadable answer; model calls keep working.

## Open questions

- none

## Amendments

- none
