# Intent: Projects behind the proxy can use the ChatGPT subscription

- **Requested by:** the owner, [issue #14](https://github.com/gavrilovdm/llm-proxy/issues/14)
- **Date:** 2026-12-22
- **Status:** accepted

## Problem

> let's add my openai subscription to the proxy with all the necessary tooling

(translated from Russian)

The proxy spends only the Claude Code session. The owner already has a ChatGPT subscription, but the projects behind the proxy cannot use it: a request to a `gpt-*` model goes to Anthropic and ends in an error.

## Desired outcome

- A project names a `gpt-*` model, keeps the same `cpx_` key and the same address, and gets an answer at the expense of the ChatGPT subscription.
- Everything the projects already get from Claude works through it: streaming, tool calls, answers by a JSON schema, images in the input.
- OpenAI's native `/v1/responses` format and OpenAI's built-in web search are available.
- The owner signs in and out with one command, sees the state of both subscriptions and does not sign in again while the session is alive.
- The subscription's models are visible in the model list, and their usage is visible in the dashboard and the report next to Claude.
- When the subscription's limit is used up, the project gets a clear error. The proxy does not switch to the other subscription by itself.

## Affected users and systems

- The owner: a second sign-in and a second subscription, whose limits are shared with the owner's own work in ChatGPT.
- `llm-proxy`.
- Projects behind the proxy: `ai-agent-layer`, `vacancy-parser`, `job-agent`, `gavrisalive`, `landing-factory`. They need no changes; each one chooses to move to `gpt-*` separately.

## Constraints

- Requests to Claude models behave as before: `tests/consumer-contracts.test.ts` passes without edits.
- The proxy starts and works when only one of the subscriptions is signed in.
- Only OpenAI's official access to the subscription: [ChatGPT plan usage in your open-source app](https://developers.openai.com/siwc/token-sharing-open-source). No internal ChatGPT addresses and no posing as Codex.
- This access is in preview and [does not accept some parameters](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations), for example `temperature` and `max_output_tokens`.
- OpenAI tokens are stored no less securely than Claude tokens: only on the owner's machine, and they do not get into logs, traces or git.
- All connected projects are allowed to use `gpt-*`, there is no separate list (the owner's decision, 2026-12-22):

  > I think we can let all projects in, because to use llm-proxy you have to connect it to the project anyway, and there, following the instructions, the project name will be added if needed, along with the other details

  (translated from Russian)

  So `AGENT_SETUP.md` must say, when a project is connected: how to give the project's name, that the ChatGPT limit is shared with the owner, and that OpenAI's access is meant for open-source and locally run applications.

## Open questions

None.
