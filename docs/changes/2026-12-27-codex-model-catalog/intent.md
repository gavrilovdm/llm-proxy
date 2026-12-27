# Intent: Codex subagents work through the proxy

- **Requested by:** the owner, after a Codex run through the proxy failed on 2026-12-27
- **Date:** 2026-12-27
- **Status:** accepted

## Problem

Codex runs that reach OpenAI through the proxy end with 400 `subscription_sharing_unsupported_capability` as soon as they start a subagent. Seen with Codex 0.180.0-alpha.5.1 on `gpt-6.2-sol` and `gpt-6.3-astra`.

Codex asks the proxy for `GET /v1/models?client_version=…`, cannot read the answer and says so in its log ("failed to decode models response"). It goes on with its built-in model catalog. There the subagents talk in `agent_message` items, which the access with a ChatGPT plan refuses.

The owner approved the fix in the proxy, not in each client: "Fix it and check it in CI" (translated from Russian).

## Desired outcome

- A Codex run through the proxy starts a subagent, gets its answer and ends normally, on both models, with no setting on the side of Codex.
- Nothing changes for the other clients of the model list.

## Affected users and systems

- Codex with this proxy as its model provider.
- Not the consumers that read `GET /v1/models` without `client_version`.

## Constraints

- The sign-in stays the official one of the proxy. A session of Codex itself is not used.
- No model list kept by hand in this repo.

## Open questions

- none
