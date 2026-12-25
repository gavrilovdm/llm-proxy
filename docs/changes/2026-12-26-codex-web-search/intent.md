# Intent: Codex can search the web through the proxy

- **Requested by:** the owner, in a session on 2026-12-26
- **Date:** 2026-12-26
- **Status:** accepted

## Problem

Agents that run on Codex can use this proxy as their model provider, except for web search. Codex sends a search to `POST /v1/alpha/search`. The proxy passes that path to Anthropic, which answers 404, so an agent that has to research a question cannot do it.

The owner, about adding the search to the proxy: "will this solve the researcher's search problem through the proxy? if so, let's do it now" (translated from Russian).

## Desired outcome

A Codex agent behind the proxy searches the web and reads pages, and names its sources, as it does with a direct sign-in.

## Affected users and systems

- Agents that run on Codex through the proxy.
- The ChatGPT plan: a search spends its limit.
- Other consumers of the proxy notice nothing.

## Constraints

- Only OpenAI's official access to the subscription, as decided in [the subscription change](../2026-12-22-openai-subscription/intent.md): no internal addresses.
- The text of a search is a prompt: it stays out of logs and, by default, out of spans.

## Open questions

None.
