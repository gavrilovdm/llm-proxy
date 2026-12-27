import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { trace } from "@opentelemetry/api";
import { InMemorySpanExporter, SimpleSpanProcessor, TracerProvider } from "@opentelemetry/sdk-trace";
import { OAuthError } from "../src/errors.js";
import type { TokenProvider } from "../src/ports.js";
import { requireSession } from "../src/startup.js";
import { completed, created, sse, textEvents, type StubEvent } from "./support/openai.js";
import { closeProxies, OPENAI_TOKEN, PROXY_KEY, RESPONSES_URL, sseData, startProxy } from "./support/openai-proxy.js";
import { jsonResponse } from "./support/stubs.js";

const spans = new InMemorySpanExporter();
const tracerProvider = new TracerProvider({ spanProcessors: [new SimpleSpanProcessor({ exporter: spans })] });

beforeAll(() => {
  trace.setGlobalTracerProvider(tracerProvider);
});

afterEach(async () => {
  await closeProxies();
  spans.reset();
});

const claudeAnswer = () =>
  jsonResponse({ id: "msg_1", content: [{ type: "text", text: "claude" }], stop_reason: "end_turn", usage: {} });
const byHost = (request: Request) =>
  request.url === RESPONSES_URL ? sse([created, ...textEvents(["pong"]), completed()]) : claudeAnswer();
const signedOut = (command: string): TokenProvider => ({
  getAccessToken: async () => {
    throw new OAuthError(`Run \`${command}\`.`, "login_required");
  },
});
const limitReached: StubEvent = {
  type: "response.failed",
  response: { error: { code: "subscription_sharing_usage_limit_exceeded", message: "Usage limit reached." } },
};

describe("two subscriptions behind one proxy", () => {
  it("R4 keeps OpenAI tokens private", async () => {
    const { chat, http, lines } = await startProxy();
    const response = await chat({}, { headers: { authorization: `Bearer ${PROXY_KEY}`, "x-api-key": PROXY_KEY } });
    const answer = JSON.stringify([...response.headers]) + (await response.text());
    const sent = http.requests[0]!;
    expect(sent.headers.get("authorization")).toBe(`Bearer ${OPENAI_TOKEN}`);
    expect(JSON.stringify([...sent.headers]) + (await sent.text())).not.toContain(PROXY_KEY);
    expect(answer + lines.join("\n")).not.toContain(OPENAI_TOKEN);
  });

  it("R10 serves one subscription without the other", async () => {
    const onlyClaude = await startProxy({ handler: byHost, openAiTokens: signedOut("llm-proxy openai login") });
    expect((await onlyClaude.chat({ model: "cpxhaiku" })).status).toBe(200);
    const refusedGpt = await onlyClaude.chat();
    expect(refusedGpt.status).toBe(401);
    expect((await refusedGpt.json()).error.message).toContain("llm-proxy openai login");

    const onlyOpenAi = await startProxy({ handler: byHost, claudeTokens: signedOut("llm-proxy login") });
    expect((await onlyOpenAi.chat()).status).toBe(200);
    const refusedClaude = await onlyOpenAi.chat({ model: "cpxhaiku" });
    expect(refusedClaude.status).toBe(401);
    expect((await refusedClaude.json()).error.message).toContain("llm-proxy login");

    const missing = signedOut("login");
    const present: TokenProvider = { getAccessToken: async () => "token" };
    await expect(requireSession({ claude: missing, openai: present })).resolves.toEqual({ claude: false, openai: true });
    await expect(requireSession({ claude: present, openai: missing })).resolves.toEqual({ claude: true, openai: false });
    await expect(requireSession({ claude: missing, openai: missing })).rejects.toMatchObject({ code: "login_required" });
  });

  it("R11 routes gpt models to OpenAI and the rest to Anthropic", async () => {
    const { chat, http } = await startProxy({ handler: byHost });
    for (const model of ["gpt-6-luna", "cpxsol", "cpxhaiku", "claude-opus-5"]) await chat({ model });
    expect(http.requests.map((request) => new URL(request.url).host)).toEqual([
      "api.openai.com",
      "api.openai.com",
      "api.anthropic.com",
      "api.anthropic.com",
    ]);
    expect(await http.requests[1]!.json()).toEqual({
      model: "gpt-6.2-sol",
      input: [{ role: "user", content: "ping" }],
      store: false,
      stream: true,
    });
  });

  it("R12 answers in chat completions format", async () => {
    const whole = await startProxy({ handler: byHost });
    expect(await (await whole.chat({ model: "cpxluna" })).json()).toMatchObject({
      object: "chat.completion",
      model: "cpxluna",
      choices: [{ index: 0, message: { role: "assistant", content: "pong" }, finish_reason: "stop" }],
      usage: {
        prompt_tokens: 100,
        completion_tokens: 7,
        total_tokens: 107,
        prompt_tokens_details: { cached_tokens: 60 },
        completion_tokens_details: { reasoning_tokens: 2 },
      },
    });

    let finish = () => {};
    const encoder = new TextEncoder();
    const encode = (events: StubEvent[]) =>
      encoder.encode(events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(""));
    const live = await startProxy({
      handler: () =>
        new Response(
          new ReadableStream({
            start(controller) {
              controller.enqueue(encode([created, ...textEvents(["first"]).slice(0, 2)]));
              finish = () => {
                controller.enqueue(encode([completed()]));
                controller.close();
              };
            },
          }),
        ),
    });
    const response = await live.chat({ stream: true, stream_options: { include_usage: true } });
    const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
    const opening = (await reader.read()).value!;
    expect(opening).toContain('"delta":{"role":"assistant","content":"first"}');
    finish();
    let rest = "";
    for (let next = await reader.read(); !next.done; next = await reader.read()) rest += next.value;
    expect(rest).toContain('"finish_reason":"stop"');
    expect(rest).toContain('"prompt_tokens":100');
    expect(rest.endsWith("data: [DONE]\n\n")).toBe(true);
  });

  it.each([
    ["max_output_tokens", "length"],
    ["content_filter", "content_filter"],
  ])("R12 reports an answer cut by %s as %s", async (reason, finishReason) => {
    const { chat } = await startProxy({
      handler: () =>
        sse([created, ...textEvents(["par"]), { ...completed({ incomplete_details: { reason } }), type: "response.incomplete" }]),
    });
    expect((await (await chat()).json()).choices[0].finish_reason).toBe(finishReason);
  });

  it.each<[string, () => Response]>([
    ["before the stream", () => jsonResponse({ error: { code: "subscription_sharing_usage_limit_exceeded", message: "Usage limit reached." } }, 429)],
    ["inside the stream", () => sse([created, limitReached])],
  ])("R20 reports the plan limit as 429 without retrying: %s", async (_name, handler) => {
    const { chat, http } = await startProxy({ handler });
    const response = await chat({ stream: true });
    expect(response.status).toBe(429);
    const { error } = await response.json();
    expect(error.code).toBe("subscription_sharing_usage_limit_exceeded");
    expect(error.message).toContain("https://chatgpt.com/settings/usage");
    expect(http.requests).toHaveLength(1);
  });

  it("R20 keeps the status, code and text of other errors", async () => {
    const answers = [
      jsonResponse({ detail: "nope", error: { type: "invalid_request_error", code: "model_not_found", message: "No such model." } }, 404),
      jsonResponse({ detail: "Unsupported parameter: x" }, 400),
      new Response("<html>", { status: 503 }),
    ];
    const { chat } = await startProxy({ handler: () => answers.shift()! });
    const missing = await chat();
    expect(missing.status).toBe(404);
    expect((await missing.json()).error).toMatchObject({ code: "model_not_found", message: "No such model." });
    const detail = await chat();
    expect(detail.status).toBe(400);
    expect((await detail.json()).error.message).toBe("Unsupported parameter: x");
    expect((await chat()).status).toBe(503);
  });

  it("names the sign-in command when ChatGPT refuses the session", async () => {
    const refusals = [
      jsonResponse({ error: { code: "subscription_sharing_invalid_user", message: "Access was revoked." } }, 401),
      sse([{ type: "response.failed", response: { error: { code: "subscription_sharing_invalid_user", message: "Access was revoked." } } }]),
    ];
    const { chat } = await startProxy({ handler: () => refusals.shift()! });
    for (let call = 0; call < 2; call++) {
      const response = await chat();
      expect(response.status).toBe(401);
      expect((await response.json()).error.message).toBe("Access was revoked. Sign in again: `llm-proxy openai login`.");
    }
  });

  it("keeps the text of an OpenAI error out of the span", async () => {
    const error = { code: "invalid_prompt", type: "invalid_request_error", message: "Refused: private prompt" };
    const { chat } = await startProxy({ handler: () => jsonResponse({ error }, 400) });
    expect((await (await chat()).json()).error.message).toBe("Refused: private prompt");
    await tracerProvider.forceFlush();
    const [span] = spans.getFinishedSpans();
    expect(JSON.stringify([span!.attributes, span!.events, span!.status])).not.toContain("private prompt");
    expect(span!.events[0]!.attributes).toMatchObject({ "exception.message": "OpenAI call failed: 400 invalid_prompt" });
  });

  it("R21 surfaces failures before and after the first chunk", async () => {
    const early = await startProxy({
      handler: () => sse([created, { type: "error", error: { type: "invalid_request_error", message: "Bad input." } }]),
    });
    const refused = await early.chat({ stream: true });
    expect(refused.status).toBe(400);
    expect((await refused.json()).error.message).toBe("Bad input.");

    const opening = [created, ...textEvents(["half"]).slice(0, 2)];
    for (const ending of [[limitReached], []]) {
      const late = await startProxy({ handler: () => sse([...opening, ...ending]) });
      const text = await (await late.chat({ stream: true })).text();
      expect(text).toContain("half");
      expect(text).toContain('data: {"error":{');
      expect(text).not.toContain("[DONE]");
      expect(text).not.toContain('"finish_reason":"stop"');
      expect(late.records).toMatchObject([{ ok: false }]);

      const whole = await late.chat();
      expect(whole.status).toBe(ending.length ? 429 : 502);

      const native = await sseData(await late.send("/v1/responses", { model: "gpt-6-luna", input: "hi", stream: true }));
      expect(native.at(-1)).toMatchObject({ type: "error", error: { message: expect.any(String) } });
    }
  });

  it("R21 answers 502 when OpenAI cannot be reached", async () => {
    const { chat, lines } = await startProxy({
      handler: () => {
        throw new TypeError("fetch failed");
      },
    });
    const response = await chat({ stream: true });
    expect(response.status).toBe(502);
    expect(lines).toContain("fetch failed");
  });

  it("R22 aborts upstream when the client leaves", async () => {
    let upstream: AbortSignal | undefined;
    const { chat, records } = await startProxy({
      handler: (request) => {
        upstream = request.signal;
        return new Response(
          new ReadableStream({
            start(controller) {
              const opening = [created, ...textEvents(["half"]).slice(0, 2)];
              controller.enqueue(
                new TextEncoder().encode(opening.map((event) => `data: ${JSON.stringify(event)}\n\n`).join("")),
              );
              request.signal.addEventListener("abort", () => controller.error(request.signal.reason));
            },
          }),
        );
      },
    });
    const client = new AbortController();
    const response = await chat({ stream: true }, { signal: client.signal });
    await response.body!.getReader().read();
    expect(upstream?.aborted).toBe(false);
    client.abort();
    await vi.waitFor(() => expect(upstream?.aborted).toBe(true));
    await vi.waitFor(() => expect(records).toMatchObject([{ ok: false }]));
  });

  it("R4 merges both model lists and survives one failing", async () => {
    const catalog = {
      models: [
        { slug: "gpt-6.2-sol", display_name: "GPT-6.2 Sol", visibility: "list" },
        { slug: "gpt-reserve", display_name: "Hidden", visibility: "hide" },
      ],
    };
    const list = async (failing: "openai" | "claude" | null) => {
      const { send } = await startProxy({
        handler: (request) => {
          const owner = request.url.startsWith("https://api.openai.com") ? "openai" : "claude";
          if (owner === failing) return jsonResponse({ error: {} }, 500);
          return jsonResponse(owner === "openai" ? catalog : { data: [{ id: "claude-opus-5" }] });
        },
      });
      const response = await send("/v1/models");
      expect(response.status).toBe(200);
      const ids: string[] = (await response.json()).data.map((model: { id: string }) => model.id);
      return ids.filter((id) => !id.startsWith("auto/"));
    };
    const claude = ["claude-opus-5", "cpxopus", "cpxsonnet", "cpxhaiku"];
    expect(await list(null)).toEqual([...claude, "gpt-6.2-sol", "cpxsol"]);
    expect(await list("openai")).toEqual(claude);
    expect(await list("claude")).toEqual(["gpt-6.2-sol", "cpxsol"]);
  });

  it("R1 R2 gives Codex OpenAI's own catalog, with subagents that a ChatGPT plan accepts", async () => {
    const catalog = {
      models: [
        { slug: "gpt-6.2-sol", visibility: "list", multi_agent_version: "v2", context_window: 500000 },
        { slug: "gpt-next", visibility: "list", multi_agent_version: "v3" },
        { slug: "gpt-5.6-luna", visibility: "hide", multi_agent_version: "v1" },
        { slug: "gpt-quiet", visibility: "list", multi_agent_version: "disabled" },
        { slug: "gpt-5.5", visibility: "list", multi_agent_version: null },
      ],
    };
    const { send, http } = await startProxy({ handler: () => jsonResponse(catalog) });
    const response = await send("/v1/models?client_version=0.180.0");
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({
      models: catalog.models.map((model, index) => (index < 2 ? { ...model, multi_agent_version: "v1" } : model)),
    });
    expect(http.requests.map((request) => request.url)).toEqual(["https://api.openai.com/v1/models"]);
  });

  it("R3 never gives Codex an empty catalog as a success", async () => {
    const ask = async (overrides: Parameters<typeof startProxy>[0]) => {
      const { send, lines } = await startProxy(overrides);
      const response = await send("/v1/models?client_version=0.180.0");
      expect((await response.json()).error.message).toEqual(expect.any(String));
      expect(lines.filter((line) => line.startsWith("OpenAI models unavailable"))).toHaveLength(1);
      return response.status;
    };
    const refusing = (error: Error): TokenProvider => ({ getAccessToken: () => Promise.reject(error) });
    expect(await ask({ handler: () => jsonResponse({ error: { message: "Too many requests." } }, 429) })).toBe(429);
    expect(await ask({ handler: () => jsonResponse({}) })).toBe(502);
    expect(await ask({ handler: () => jsonResponse({ models: [] }) })).toBe(502);
    expect(await ask({ handler: () => jsonResponse({ models: [{}, { slug: 42 }] }) })).toBe(502);
    expect(await ask({ openAiTokens: refusing(new OAuthError("Not signed in.", "login_required")) })).toBe(401);
    expect(await ask({ openAiTokens: refusing(new OAuthError("Try later.", "temporarily_unavailable")) })).toBe(503);
    expect(await ask({ openAiTokens: { getAccessToken: () => new Promise(() => {}) } })).toBe(502);
  }, 8_000);

  it("logs why the Claude models are missing, but not a missing sign-in", async () => {
    const gptOnly = { models: [{ slug: "gpt-6-luna", visibility: "list" }] };
    const handler = (request: Request) =>
      request.url.startsWith("https://api.openai.com") ? jsonResponse(gptOnly) : jsonResponse({}, 529);
    const warnings = async (claudeTokens?: TokenProvider) => {
      const { send, lines } = await startProxy({ handler, ...(claudeTokens ? { claudeTokens } : {}) });
      expect((await send("/v1/models")).status).toBe(200);
      return lines.filter((line) => line.startsWith("Claude models unavailable"));
    };
    const rejecting = (error: Error): TokenProvider => ({ getAccessToken: () => Promise.reject(error) });
    expect(await warnings()).toEqual(["Claude models unavailable: HTTP 529"]);
    expect(await warnings(rejecting(new Error("refresh failed")))).toEqual(["Claude models unavailable: refresh failed"]);
    expect(await warnings(rejecting(new OAuthError("Not signed in.", "login_required")))).toEqual([]);
  });

  it("R23 does not wait for an OpenAI session that hangs", async () => {
    const { send } = await startProxy({
      handler: () => jsonResponse({ data: [{ id: "claude-opus-5" }] }),
      openAiTokens: { getAccessToken: () => new Promise(() => {}) },
    });
    const { data } = await (await send("/v1/models")).json();
    expect(data[0].id).toBe("claude-opus-5");
  }, 8_000);

  it("R4 keeps an unreadable answer out of the log", async () => {
    const { chat, lines } = await startProxy({ handler: () => new Response('data: {"delta":"private answer\n\n') });
    expect((await chat()).status).toBe(502);
    expect(lines.join("\n")).not.toContain("private answer");
  });

  it("R20 answers 400 to a malformed request", async () => {
    const { chat, send, http } = await startProxy();
    const native = { model: "gpt-6-luna", input: "hi" };
    const answers = [
      await chat({ messages: [null] }),
      await chat({ tools: {} }),
      await send("/v1/responses", { ...native, tools: {} }),
      await send("/v1/responses", { ...native, input: {} }),
      await send("/v1/responses", null),
      await send("/v1/responses", native, { body: "{" }),
    ];
    expect(answers.map((answer) => answer.status)).toEqual([400, 400, 400, 400, 400, 400]);
    expect(http.requests).toHaveLength(0);
  });

  it("R24 records gpt calls in the journal, log and span", async () => {
    const { chat, send, records, lines } = await startProxy();
    await (await chat({ model: "cpxluna" })).text();
    await (await send("/v1/responses", { model: "cpxluna", input: "hi", stream: true })).text();
    await vi.waitFor(() => expect(records).toHaveLength(2));

    const usage = { project: "job-agent", model: "cpxluna", ok: true, input: 30, output: 7, cacheRead: 60, cacheWrite: 10 };
    expect(records).toMatchObject([{ ...usage, stream: false }, { ...usage, stream: true }]);
    expect(lines.filter((line) => line.startsWith("usage project=job-agent model=cpxluna in=30 out=7"))).toHaveLength(2);
    await tracerProvider.forceFlush();
    expect(spans.getFinishedSpans().map((span) => span.attributes)).toMatchObject(
      Array(2).fill({ "gen_ai.provider.name": "openai", "gen_ai.response.model": "gpt-6-luna" }),
    );
  });
});
