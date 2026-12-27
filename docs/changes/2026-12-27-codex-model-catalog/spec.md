# Spec: Codex subagents work through the proxy

Intent: [intent.md](intent.md)
Status: draft

## Requirements

1. R1: `GET /v1/models` and `GET /models` with the query parameter `client_version` answer with the model catalog that OpenAI gives to the proxy's ChatGPT session: the same models in the same order, hidden ones included, with every field unchanged except the one in R2. The answer has no Claude models, aliases or `auto/<profile>` names, and Claude is not asked.
2. R2: In that answer a model with `multi_agent_version` `v2` has `v1`. Any other value, or no value, stays.
3. R3: When the catalog cannot be had, the request with `client_version` gets an error in the OpenAI format and a line in the log: 401 when the proxy is not signed in to ChatGPT, 503 when the sign-in cannot be refreshed now, 502 otherwise, a timeout of 5 seconds included.
4. R4: Without `client_version` the answer stays as it is today.

## Acceptance criteria

- R1, R2: `it("R1 R2 gives Codex OpenAI's own catalog, with subagents that a ChatGPT plan accepts")` (`tests/openai-proxy.test.ts`): three models (`v2`, `v1` and hidden, no version) come back with one field changed, and only OpenAI is asked.
- R3: `it("R3 answers Codex with an error when OpenAI's catalog is missing")` (`tests/openai-proxy.test.ts`): 502 for a failing upstream, 401 without a sign-in, 503 for a failed refresh.
- R4: `it("R23 R4 merges both model lists and survives one failing")` (`tests/openai-proxy.test.ts`): the list without the parameter, as before.

## Live check before the merge

No test in CI can show the outcome of the intent: it needs the real Codex and a ChatGPT session. Before the merge, one Codex run per model goes through a build of the branch, with no setting about subagents. On `gpt-6.2-sol` and on `gpt-6.3-astra` it starts a subagent, gets its answer, sends it a second task and ends with exit code 0. The PR shows the result.

## Tests this change rewrites

- `R23 merges both model lists and survives one failing` (`tests/openai-proxy.test.ts`) → the same checks under a name that also cites R4 of this spec.

## Design

- `src/openai/models.ts`: the type of the catalog and the function that changes `multi_agent_version`.
- `src/openai/forward.ts`: one function fetches the catalog; the present list and the answer for Codex are built from it.
- `src/proxy/server.ts`: the model list route looks at `client_version` and answers with the catalog or the error.
- README and `AGENTS.md` say what Codex gets and what to check after a Codex update.

What the design rests on, checked live on 2026-12-27:

- OpenAI's answer to the proxy is already in the format that Codex reads: `{"models": [...]}`, 13 models, about 900 KB, the same with and without `client_version`.
- Codex sends `GET /v1/models?client_version=0.180.0`.
- With `v1` in the catalog both models ran a subagent through the proxy; no `agent_message` was sent. With `v2` both ended with the 400 above.
- The task text in `agent_message` is encrypted, and OpenAI refuses a request with a changed `collaboration` tool, so the proxy cannot translate the items instead.

OpenAI's page on the limits of this access says that Codex coordinates child agents "through supported function/custom tool calls" ([preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)). That `multi_agent_version` selects this is not documented; it is known only from the runs above.

## Decisions by default

- Codex is recognised by `client_version`, not by its user agent, because the parameter belongs to this request and names the format that the client expects. The owner objects in the PR or it stands.
- An error, not today's merged list, when the catalog is missing, because Codex cannot read that list anyway. In both cases Codex goes on with its built-in catalog.
- `v1` for every model, not only for the two that were checked, because the refusal is about the access and not the model.

## Out of scope

- The older kind of subagents in other clients than Codex.
- Any change to `/v1/responses`.

## Risks and flagged concerns

- **A Codex update can drop the old kind of subagents or rename the field.** Then subagents fail again as today, and runs without subagents go on. `AGENTS.md` gets the line to check one run with a subagent after an update. No decision needed.
- **Codex starts to use OpenAI's catalog instead of its built-in one.** Context sizes and base instructions then come from OpenAI, as they do for Codex with its own sign-in. Runs may differ slightly from today's. No decision needed.

## Open questions

- none

## Amendments

Changes after the spec was accepted: date, the owner's words, the changed IDs.

- none
