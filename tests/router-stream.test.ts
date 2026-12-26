import { afterEach, describe, expect, it } from "vitest";
import { closeProxies, RESPONSES_URL, sseData, startProxy } from "./support/openai-proxy.js";
import { jsonResponse } from "./support/stubs.js";
import {
  ANTHROPIC_MESSAGES,
  claudeMessage,
  claudeStart,
  claudeStream,
  claudeStreamError,
  claudeTextEvents,
  openAiText,
  sentBody,
} from "./support/router.js";
import { parseRouterConfig } from "../src/router/profiles.js";

afterEach(closeProxies);

const config = parseRouterConfig({
  classifier: "off",
  profiles: {
    duo: { candidates: [{ model: "claude-opus-5-6", effort: "high" }, { model: "gpt-6.3-astra", effort: "medium" }] },
    pair: { candidates: [{ model: "claude-opus-5-6", effort: "medium" }, { model: "claude-sonnet-5-6", effort: "low" }] },
    plain: { candidates: [{ model: "claude-haiku-5-5" }] },
  },
});

const ask = (profile: string, extra: Record<string, unknown> = {}) => ({
  model: `auto/${profile}`,
  messages: [{ role: "user", content: "ping" }],
  ...extra,
});

describe("routed Claude streams", () => {
  it("R17 an error in a Claude stream before content falls back", async () => {
    for (const type of ["overloaded_error", "rate_limit_error"]) {
      const proxy = await startProxy({
        router: { config },
        handler: (request) =>
          request.url === ANTHROPIC_MESSAGES
            ? claudeStream([claudeStart, { type: "ping" }, claudeStreamError(type)])
            : openAiText("from gpt"),
      });
      const response = await proxy.chat(ask("duo", { stream: true }));
      expect(response.status).toBe(200);
      const text = await response.text();
      expect(text).toContain("from gpt");
      expect(text).not.toContain(type);
      expect(text.match(/"role":"assistant"/g)).toHaveLength(1);
      expect(proxy.http.requests.map((request) => request.url)).toEqual([ANTHROPIC_MESSAGES, RESPONSES_URL]);

      proxy.http.requests.length = 0;
      await proxy.chat(ask("duo", { stream: true }));
      const expected = type === "rate_limit_error" ? [RESPONSES_URL] : [ANTHROPIC_MESSAGES, RESPONSES_URL];
      expect(proxy.http.requests.map((request) => request.url)).toEqual(expected);
      await closeProxies();
    }

    const invalid = await startProxy({
      router: { config },
      handler: (request) =>
        request.url === ANTHROPIC_MESSAGES ? claudeStream([claudeStart, claudeStreamError("invalid_request_error", "bad image")]) : openAiText(),
    });
    const refused = await invalid.chat(ask("duo", { stream: true }));
    expect(refused.status).toBe(400);
    expect(await refused.json()).toEqual({ type: "error", error: { type: "invalid_request_error", message: "bad image" } });
    expect(invalid.http.requests).toHaveLength(1);
    await closeProxies();

    for (const [type, status] of [["billing_error", 402], ["conflict_error", 409]] as const) {
      const proxy = await startProxy({
        router: { config },
        handler: (request) => (request.url === ANTHROPIC_MESSAGES ? claudeStream([claudeStart, claudeStreamError(type)]) : openAiText()),
      });
      const back = await proxy.chat(ask("duo", { stream: true }));
      expect(back.status).toBe(status);
      expect(proxy.http.requests).toHaveLength(1);
      await closeProxies();
    }

    const last = await startProxy({
      router: { config },
      handler: () => claudeStream([claudeStart, claudeStreamError("overloaded_error", "busy")]),
    });
    const failed = await last.chat(ask("pair", { stream: true }));
    expect(failed.status).toBe(529);
    expect((await failed.json()).error).toEqual({ type: "overloaded_error", message: "busy" });
    expect(last.http.requests).toHaveLength(2);
    await closeProxies();

    const late = await startProxy({
      router: { config },
      handler: (request) =>
        request.url === ANTHROPIC_MESSAGES
          ? claudeStream([claudeStart, ...claudeTextEvents("half").slice(0, 2), claudeStreamError("overloaded_error")])
          : openAiText("never"),
    });
    const started = await late.chat(ask("duo", { stream: true }));
    expect(started.status).toBe(200);
    const startedText = await started.text();
    expect(startedText).toContain("half");
    expect(startedText).not.toContain("never");
    expect(late.http.requests).toHaveLength(1);
    await closeProxies();

    const broken = await startProxy({
      router: { config },
      handler: (request) => {
        if (request.url !== ANTHROPIC_MESSAGES) return openAiText("never");
        const events = [claudeStart, ...claudeTextEvents("half").slice(0, 2)];
        let sent = false;
        const body = new ReadableStream({
          pull(controller) {
            if (sent) return new Promise<void>((resolve) => setTimeout(() => resolve(controller.error(new TypeError("terminated"))), 20));
            sent = true;
            for (const event of events) controller.enqueue(new TextEncoder().encode(`event: x\ndata: ${JSON.stringify(event)}\n\n`));
          },
        });
        return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
      },
    });
    const cut = await broken.chat(ask("duo", { stream: true }));
    expect(await cut.text()).toContain("half");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(broken.lines).toContain("route profile=duo tier=standard model=claude-opus-5-6 skipped=");
    expect(broken.http.requests).toHaveLength(1);
    await closeProxies();

    const explicit = await startProxy({
      handler: () => claudeStream([claudeStart, claudeStreamError("overloaded_error")]),
    });
    const today = await explicit.chat({ model: "claude-opus-5-6", stream: true, messages: [{ role: "user", content: "ping" }] });
    expect(today.status).toBe(200);
    const chunks = await sseData(today);
    expect(chunks[0].choices[0].delta).toEqual({ role: "assistant" });
    expect(explicit.http.requests).toHaveLength(1);
  });

  it("R17 a Claude stream that ends before content falls back", async () => {
    const proxy = await startProxy({
      router: { config },
      handler: (request) => (request.url === ANTHROPIC_MESSAGES ? claudeStream([claudeStart]) : openAiText("from gpt")),
    });
    const response = await proxy.chat(ask("duo", { stream: true }));
    expect(response.status).toBe(200);
    const text = await response.text();
    expect(text).toContain("from gpt");
    expect(text.match(/"role":"assistant"/g)).toHaveLength(1);
    expect(proxy.lines).toContain("route profile=duo tier=standard model=gpt-6.3-astra skipped=claude-opus-5-6");
    await closeProxies();

    const explicit = await startProxy({ handler: () => claudeStream([claudeStart]) });
    const today = await explicit.chat({ model: "claude-opus-5-6", stream: true, messages: [{ role: "user", content: "ping" }] });
    expect(today.status).toBe(200);
    expect(await today.text()).toContain("[DONE]");
  });

  it("R17 a network failure inside a held Claude stream falls back", async () => {
    const proxy = await startProxy({
      router: { config },
      handler: (request) => {
        if (request.url !== ANTHROPIC_MESSAGES) return openAiText("from gpt");
        const body = new ReadableStream({
          start(controller) {
            controller.enqueue(new TextEncoder().encode(`event: message_start\ndata: ${JSON.stringify(claudeStart)}\n\n`));
            controller.error(new TypeError("terminated"));
          },
        });
        return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
      },
    });
    const response = await proxy.chat(ask("duo", { stream: true }));
    expect(response.status).toBe(200);
    expect(await response.text()).toContain("from gpt");
  });

  it("R18 a Claude candidate gets the profile's effort", async () => {
    const proxy = await startProxy({ router: { config }, handler: () => claudeMessage("ok") });
    const bodies = async () => Promise.all(proxy.http.requests.splice(0).map(sentBody));

    await proxy.chat(ask("duo"));
    expect((await bodies())[0]!.output_config).toEqual({ effort: "high" });
    await proxy.chat(ask("duo", { reasoning_effort: "max" }));
    expect((await bodies())[0]!.output_config).toEqual({ effort: "max" });
    await proxy.chat(ask("duo", { reasoning_effort: "minimal" }));
    expect((await bodies())[0]!.output_config).toEqual({ effort: "high" });
    await proxy.chat(ask("plain"));
    expect((await bodies())[0]!.output_config).toBeUndefined();
    await proxy.chat(ask("plain", { reasoning_effort: "high" }));
    expect((await bodies())[0]!.output_config).toBeUndefined();
    await proxy.chat({ model: "claude-opus-5-6", reasoning_effort: "high", messages: [{ role: "user", content: "ping" }] });
    expect((await bodies())[0]!.output_config).toBeUndefined();
    await closeProxies();

    let refusal = { type: "invalid_request_error", message: "output_config.effort: Extra inputs are not permitted" };
    const strict = await startProxy({
      router: { config },
      handler: async (request) => ((await sentBody(request)).output_config ? jsonResponse({ type: "error", error: refusal }, 400) : claudeMessage("plain")),
    });
    const resent = await strict.chat(ask("duo"));
    expect(resent.status).toBe(200);
    expect((await resent.json()).choices[0].message.content).toBe("plain");
    const sent = await Promise.all(strict.http.requests.splice(0).map(sentBody));
    expect(sent.map((body) => body.output_config)).toEqual([{ effort: "high" }, undefined]);
    expect(strict.lines).toContain("route effort-dropped model=claude-opus-5-6");

    refusal = { type: "invalid_request_error", message: "messages: roles must alternate" };
    const other = await strict.chat(ask("duo"));
    expect(other.status).toBe(400);
    expect(strict.http.requests).toHaveLength(1);
  });
});
