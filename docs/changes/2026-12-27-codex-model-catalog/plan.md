# Plan: Codex subagents work through the proxy

Spec: [spec.md](spec.md)

## Files

- `src/openai/models.ts` — the type of the catalog; the change of `multi_agent_version`
- `src/openai/forward.ts` — one fetch of the catalog for the present list and for Codex; a refusal of OpenAI keeps its status
- `src/proxy/server.ts` — the answer to a request with `client_version`
- `tests/openai-proxy.test.ts` — the tests below
- `README.md`, `AGENTS.md` — what Codex gets, and what to check after an update
- `package.json`, `package-lock.json` — version 0.8.1
- `docs/changes/2026-12-27-codex-model-catalog/*.md` — these artifacts

## Order of work

1. Tests on the stub that fail, then the catalog, the fetch and the route.
2. Documentation and the version.
3. The live check of the spec: one Codex run per model against this build on a separate port.

## Tests that prove it

- `R1 R2 gives Codex OpenAI's own catalog, with subagents that a ChatGPT plan accepts` (`tests/openai-proxy.test.ts`) → R1, R2
- `R3 never gives Codex an empty catalog as a success` (`tests/openai-proxy.test.ts`) → R3
- `R4 merges both model lists and survives one failing` (`tests/openai-proxy.test.ts`) → R4

## Riskiest step

The shared fetch in `src/openai/forward.ts`: the present model list uses it too. The tests of that list and `tests/consumer-contracts.test.ts` pass without a changed expectation.

## Rejected options

- Translating `agent_message` items in `/v1/responses` — the task text is encrypted, and OpenAI refuses a changed `collaboration` tool
- A catalog file for each Codex client — every client would need a setting and a copy to keep up to date

## Departures

- The test of R4 is named `R4 merges both model lists and survives one failing`, without the older ID that the spec keeps in its name: `ids_check.py` refuses an ID of another spec in a changed test. The test itself does not change.
