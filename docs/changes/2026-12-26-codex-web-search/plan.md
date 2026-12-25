# Plan: Codex can search the web through the proxy

Spec: [spec.md](spec.md)

## Files

- `src/openai/search-request.ts` — a search request into a Responses request, and the 400 refusals
- `src/openai/forward.ts` — a search as a call whose answer is `{"output": text}`
- `src/proxy/server.ts` — the route; reading a JSON object is shared with `/v1/responses`
- `tests/openai-search.test.ts` — the tests below
- `README.md`, `AGENTS.md` — the endpoint, its limits, the setting Codex needs
- `package.json`, `package-lock.json` — version 0.7.0
- `docs/changes/2026-12-26-codex-web-search/*.md` — these artifacts

## Order of work

1. Tests on the stub that fail, then the module, the call and the route.
2. Documentation and the version.
3. A live run of Codex against this build on a separate port: a search, a page, a cached search.

   Done on 2026-12-26 on port 8799. Codex found a release with its date and source, read a given page and ran a cached search; each search took 7 to 11 seconds. After the review fixes, direct requests with `indexed`, `cached` and `filters.allowed_domains` were accepted and answered in 7 to 8 seconds. Whether OpenAI enforces the filter or the indexed mode was not tested.

## Tests that prove it

- `tests/openai-search.test.ts` → R1, R2, R3, R4, R5

## Riskiest step

The route in `src/proxy/server.ts`: every consumer passes through it. `tests/consumer-contracts.test.ts` and `tests/openai-responses.test.ts` pass without edits.

## Rejected options

- Passing the request to OpenAI's alpha address — not part of the official access
- Fetching pages in the proxy — a new way out to the network with the proxy's rights

## Departures

- none
