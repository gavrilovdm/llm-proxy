# Intent: A router picks an available model for a task profile

- **Requested by:** the owner, in a session on 2026-12-26; issues [#32](https://github.com/gavrilovdm/llm-proxy/issues/32), [#33](https://github.com/gavrilovdm/llm-proxy/issues/33), [#34](https://github.com/gavrilovdm/llm-proxy/issues/34)
- **Date:** 2026-12-26
- **Status:** accepted

## Problem

The proxy picks the subscription by the model name and nothing else. When that subscription is out of its limit, signed out or down, the request fails, even when the other subscription could answer it.

The owner: "what do you think about adding a router to llm-proxy that automatically uses another provider when the chosen one cannot be used? Say the reviewer ran out of Anthropic limits, and the router in the proxy sent the request to the OpenAI subscription. Any number of other providers could be connected too, like DeepSeek or OpenRouter" (translated from Russian).

Every consumer names a fixed model, so a new model release means a change in each of them. The owner, about hub's roles: "models get old over time and you have to go and update them in the code" (translated from Russian).

## Desired outcome

The owner chose stages 1 and 2 of the proposed plan and "a hybrid scheme: a deterministic router + a classifier (Haiku or an OpenAI analogue)" (translated from Russian). For this repo that means:

- A client can ask for a task profile instead of a model. The proxy keeps, for each profile, an ordered list of candidate models and sends the request to the first one that can take it now.
- A subscription that hit its limit or lost its sign-in is skipped until it works again: the request that met the limit goes on to the next candidate, and later requests go straight to it. A server error or a network failure sends the same request to the next candidate. A request the upstream rejects as invalid goes back to the client: it neither falls back nor takes the subscription out.
- A small classifier rates how hard and how risky a request is, and the deterministic part can use that rating to choose inside the profile. The classifier never names a model. By default it only logs its rating (`shadow`), as issue #33 says, until it is switched on.
- Agent runtimes (Codex, Claude Code) can ask the proxy which model, effort and runtime to start a run with, and report a limit they hit.
- A new model reaches every consumer of a profile by a change in the proxy alone.

## Affected users and systems

- Consumers that ask for a profile: they get fallback and the profile's current model.
- Consumers that name a model or a `cpx*` alias: nothing changes for them.
- hub's roles: they use the route for agent runtimes ([gavrilovdm/hub#317](https://github.com/gavrilovdm/hub/issues/317)).
- Both subscriptions: the classifier spends a little of one of them.

## Constraints

- A run of an agent never switches model or runtime while it runs, as the owner decided for hub's GPT roles on 2026-12-26 ([gavrilovdm/hub#312](https://github.com/gavrilovdm/hub/issues/312)). The runtime asks for a route before the run instead.
- The proxy never switches a model after it started sending the answer.
- The content of a request cannot lower its own handling: the classifier can raise a tier, never lower it below the profile's floor.
- A fallback can send a project's prompts to the other subscription. A project can be limited to a list of providers, and neither a fallback nor a route ever picks a provider outside it; a route request can also name providers to avoid.
- Explicit model names, the `cpx*` aliases and the consumer contracts keep working as they are.
- The proxy keeps listening on `127.0.0.1` only; prompt text stays out of logs and, by default, out of spans, including the classifier's input.
- New providers such as DeepSeek or OpenRouter are stage 3, out of this change; adding one later is a registry entry and an adapter.

## Open questions

None. The owner chose the stages and the scheme; the defaults will be set in the spec.
