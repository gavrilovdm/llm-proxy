import { afterEach, describe, expect, it } from "vitest";
import { closeProxies, startProxy } from "./support/openai-proxy.js";
import { completed, created, sse, textEvents } from "./support/openai.js";
import { jsonResponse } from "./support/stubs.js";
import { ANTHROPIC_MESSAGES, claudeMessage, claudeRating, isClassifierCall, openAiText, sentBody } from "./support/router.js";
import { parseRouterConfig, type ClassifierMode } from "../src/router/profiles.js";
import { OAuthError } from "../src/errors.js";

afterEach(closeProxies);

function config(classifier: ClassifierMode) {
  return parseRouterConfig({
    classifier,
    profiles: {
      tiered: { candidates: [{ model: "claude-sonnet-5-6" }], high: [{ model: "claude-opus-5-6" }] },
      flat: { candidates: [{ model: "claude-sonnet-5-6" }] },
    },
  });
}

const never = () => new Promise<void>(() => {});
const now = () => Promise.resolve();

async function routed(options: {
  mode: ClassifierMode;
  rating?: () => Response | Promise<Response>;
  wait?: () => Promise<void>;
  profile?: string;
  text?: string;
}) {
  const proxy = await startProxy({
    router: { config: config(options.mode), wait: options.wait ?? never },
    handler: async (request) => {
      if (request.url === ANTHROPIC_MESSAGES && isClassifierCall(await sentBody(request))) {
        return options.rating ? options.rating() : claudeRating({ complexity: "low", risk: "low" });
      }
      return request.url === ANTHROPIC_MESSAGES ? claudeMessage("answer") : openAiText("answer");
    },
  });
  const response = await proxy.chat({
    model: `auto/${options.profile ?? "tiered"}`,
    messages: [
      { role: "user", content: "earlier turn" },
      { role: "assistant", content: "ok" },
      { role: "user", content: options.text ?? "rotate the OAuth refresh under concurrent writers" },
    ],
  });
  expect(response.status).toBe(200);
  const bodies = await Promise.all(proxy.http.requests.map(sentBody));
  return {
    proxy,
    classifierCalls: bodies.filter(isClassifierCall),
    answeredBy: bodies.filter((body) => !isClassifierCall(body)).map((body) => body.model),
  };
}

describe("the classifier", () => {
  it("R10 a plain string input is rated too", async () => {
    const proxy = await startProxy({
      router: { config: config("on"), wait: never },
      handler: async (request) =>
        isClassifierCall(await sentBody(request)) ? claudeRating({ complexity: "high", risk: "low" }) : claudeMessage("answer"),
    });
    await proxy.send("/v1/chat/completions", { model: "auto/tiered", input: "migrate the billing tables" });
    const bodies = await Promise.all(proxy.http.requests.map(sentBody));
    expect(JSON.stringify(bodies.filter(isClassifierCall))).toContain("migrate the billing tables");
    expect(bodies.filter((body) => !isClassifierCall(body)).map((body) => body.model)).toEqual(["claude-opus-5-6"]);
  });

  it("R11 a lost Claude sign-in in the classifier cools Claude", async () => {
    const proxy = await startProxy({
      router: {
        config: parseRouterConfig({
          classifier: "on",
          profiles: {
            tiered: { candidates: [{ model: "claude-sonnet-5-6" }, { model: "gpt-6-luna" }], high: [{ model: "claude-opus-5-6" }] },
            classify: { candidates: [{ model: "claude-haiku-5-5" }] },
          },
        }),
        wait: never,
      },
      claudeTokens: { getAccessToken: async () => Promise.reject(new OAuthError("sign in again", "login_required")) },
      handler: () => openAiText("luna"),
    });
    const route = await proxy.send("/v1/route", { profile: "tiered", text: "anything" });
    const body = await route.json();
    expect(body).toMatchObject({ tier: "standard", model: "gpt-6-luna" });
  });

  it("R10 a high rating selects the high list", async () => {
    for (const rating of [{ complexity: "high", risk: "low" }, { complexity: "low", risk: "high" }]) {
      const { answeredBy, classifierCalls } = await routed({ mode: "on", rating: () => claudeRating(rating) });
      expect(answeredBy).toEqual(["claude-opus-5-6"]);
      const sent = JSON.stringify(classifierCalls[0]);
      expect(sent).toContain("rotate the OAuth refresh under concurrent writers");
      expect(sent).not.toContain("earlier turn");
      expect(classifierCalls[0]!.model).toBe("claude-haiku-5-5");
      await closeProxies();
    }
    const low = await routed({ mode: "on", rating: () => claudeRating({ complexity: "medium", risk: "low" }) });
    expect(low.answeredBy).toEqual(["claude-sonnet-5-6"]);
    await closeProxies();

    const long = await routed({ mode: "on", text: "x".repeat(9000) });
    expect(JSON.stringify(long.classifierCalls[0])).not.toContain("x".repeat(4001));
    expect(JSON.stringify(long.classifierCalls[0])).toContain("x".repeat(4000));
  });

  it("R11 the classifier never lowers the tier", async () => {
    const cases: { rating?: () => Response | Promise<Response>; wait?: () => Promise<void>; profile?: string }[] = [
      { rating: () => jsonResponse({ type: "error", error: { type: "api_error", message: "x" } }, 500) },
      { rating: () => new Promise<Response>(() => {}), wait: now },
      { rating: () => claudeRating({ complexity: "extreme", risk: "low" }) },
      { rating: () => claudeRating({ complexity: "low" }) },
      { rating: () => claudeRating({ complexity: "high", risk: "high" }), profile: "flat" },
    ];
    for (const entry of cases) {
      const { answeredBy } = await routed({ mode: "on", ...entry });
      expect(answeredBy).toEqual(["claude-sonnet-5-6"]);
      await closeProxies();
    }

    const gptOnly = parseRouterConfig({
      classifier: "on",
      profiles: { tiered: { candidates: [{ model: "gpt-6.2-sol" }], high: [{ model: "gpt-6.3-astra" }] } },
    });
    const proxy = await startProxy({
      router: { config: gptOnly, wait: never },
      handler: async (request) => {
        const body = await sentBody(request);
        if (isClassifierCall(body)) {
          return sse([created, ...textEvents([JSON.stringify({ complexity: "high", risk: "low" })]), completed()]);
        }
        return openAiText("answer");
      },
    });
    expect((await proxy.send("/v1/route/report", { provider: "anthropic", outcome: "usage-limit" })).status).toBe(204);
    const response = await proxy.chat({ model: "auto/tiered", messages: [{ role: "user", content: "hard" }] });
    expect(response.status).toBe(200);
    const models = (await Promise.all(proxy.http.requests.map(sentBody))).map((body) => body.model);
    expect(models).toEqual(["gpt-6-luna", "gpt-6.3-astra"]);
  });

  it("R12 the classifier modes", async () => {
    let release: () => void = () => {};
    const held = new Promise<Response>((resolve) => {
      release = () => resolve(claudeRating({ complexity: "high", risk: "high" }));
    });
    const shadow = await routed({ mode: "shadow", rating: () => held });
    expect(shadow.answeredBy).toEqual(["claude-sonnet-5-6"]);
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(shadow.proxy.lines).toContain("route-shadow profile=tiered would=high");
    await closeProxies();

    const off = await routed({ mode: "off" });
    expect(off.classifierCalls).toHaveLength(0);
    expect(off.answeredBy).toEqual(["claude-sonnet-5-6"]);

    expect(parseRouterConfig({}).classifier).toBe("shadow");
    await closeProxies();

    const selfRated = await startProxy({
      router: {
        config: parseRouterConfig({
          classifier: "on",
          profiles: { classify: { candidates: [{ model: "claude-haiku-5-5" }], high: [{ model: "claude-opus-5-6" }] } },
        }),
        wait: never,
      },
      handler: () => claudeMessage("plain"),
    });
    await selfRated.chat({ model: "auto/classify", messages: [{ role: "user", content: "rate this" }] });
    const sent = await Promise.all(selfRated.http.requests.map(sentBody));
    expect(sent.map((body) => body.model)).toEqual(["claude-haiku-5-5"]);
    expect(sent.some(isClassifierCall)).toBe(false);
  });
});
