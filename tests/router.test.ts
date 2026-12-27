import { afterEach, describe, expect, it } from "vitest";
import { closeProxies, startProxy } from "./support/openai-proxy.js";
import { completed, created, sse, textEvents } from "./support/openai.js";
import { fakeClock, jsonResponse } from "./support/stubs.js";
import { ANTHROPIC_MESSAGES, claudeMessage, openAiText, sentBody } from "./support/router.js";
import { parseRouterConfig } from "../src/router/profiles.js";
import { RESPONSES_URL } from "./support/openai-proxy.js";
import { OAuthError } from "../src/errors.js";
import type { UsageRecord } from "../src/ports.js";

afterEach(closeProxies);

const quiet = { classifier: "off" as const };

function config(profiles: Record<string, unknown>) {
  return parseRouterConfig({ ...quiet, profiles });
}

const twoWay = config({
  duo: { candidates: [{ model: "claude-opus-5-6", effort: "medium" }, { model: "gpt-6.3-astra", effort: "high" }] },
  reverse: { candidates: [{ model: "gpt-6.2-sol", effort: "high" }, { model: "claude-sonnet-5-6" }] },
});

const ask = (profile: string, extra: Record<string, unknown> = {}) => ({
  model: `auto/${profile}`,
  messages: [{ role: "user", content: "ping" }],
  ...extra,
});

describe("auto requests", () => {
  it("R1 sends an auto request to the first available candidate", async () => {
    const proxy = await startProxy({
      router: { config: twoWay },
      handler: (request) => (request.url === ANTHROPIC_MESSAGES ? claudeMessage("from claude") : openAiText("from gpt")),
    });
    const toClaude = await proxy.chat(ask("duo", { temperature: 0.2 }));
    expect(toClaude.status).toBe(200);
    expect((await toClaude.json()).choices[0].message.content).toBe("from claude");
    const claudeBody = await sentBody(proxy.http.requests[0]!);
    expect(proxy.http.requests[0]!.url).toBe(ANTHROPIC_MESSAGES);
    expect(claudeBody.model).toBe("claude-opus-5-6");

    const toGpt = await proxy.chat(ask("reverse"));
    expect((await toGpt.json()).choices[0].message.content).toBe("from gpt");
    const gptRequest = proxy.http.requests[1]!;
    expect(gptRequest.url).toBe(RESPONSES_URL);
    const gptBody = await sentBody(gptRequest);
    expect(gptBody.model).toBe("gpt-6.2-sol");
    expect(gptBody.reasoning).toEqual({ effort: "high" });

    await proxy.chat(ask("reverse", { reasoning_effort: "low" }));
    expect((await sentBody(proxy.http.requests[2]!)).reasoning).toEqual({ effort: "low" });
  });

  it("R2 refuses an unknown profile", async () => {
    const proxy = await startProxy({ router: { config: twoWay } });
    const response = await proxy.chat(ask("nope"));
    expect(response.status).toBe(400);
    expect((await response.json()).error.type).toBe("invalid_request_error");
    expect(proxy.http.requests).toHaveLength(0);
  });

  it("R3 tries the next candidate on a failure before the answer", async () => {
    const failures: (() => Response | Promise<Response>)[] = [
      () => jsonResponse({ type: "error", error: { type: "rate_limit_error", message: "slow down" } }, 429),
      () => jsonResponse({ type: "error", error: { type: "authentication_error", message: "no" } }, 401),
      () => jsonResponse({ type: "error", error: { type: "overloaded_error", message: "busy" } }, 503),
      () => Promise.reject(new TypeError("fetch failed")),
    ];
    for (const fail of failures) {
      const proxy = await startProxy({
        router: { config: twoWay },
        handler: (request) => (request.url === ANTHROPIC_MESSAGES ? fail() : openAiText("fallback")),
      });
      const response = await proxy.chat(ask("duo"));
      expect(response.status).toBe(200);
      expect((await response.json()).choices[0].message.content).toBe("fallback");
      expect((await sentBody(proxy.http.requests[1]!)).model).toBe("gpt-6.3-astra");
      await closeProxies();
    }

    const refused = await startProxy({
      router: { config: twoWay },
      handler: () => jsonResponse({ type: "error", error: { type: "invalid_request_error", message: "bad" } }, 400),
    });
    const response = await refused.chat(ask("duo"));
    expect(response.status).toBe(400);
    expect(refused.http.requests).toHaveLength(1);
  });

  it("R4 never switches after the answer started", async () => {
    const proxy = await startProxy({
      router: { config: twoWay },
      handler: (request) =>
        request.url === RESPONSES_URL
          ? sse([created, ...textEvents(["half"]), { type: "response.failed", response: { error: { code: "server_error", message: "boom" } } }])
          : claudeMessage("never"),
    });
    const response = await proxy.chat(ask("reverse", { stream: true }));
    expect(response.status).toBe(200);
    const text = await response.text();
    expect(text).toContain("half");
    expect(text).not.toContain("never");
    expect(proxy.http.requests).toHaveLength(1);
  });

  it("R5 a limit puts the subscription in a cooldown", async () => {
    const clock = fakeClock();
    let claudeAnswer: () => Response = () =>
      new Response(JSON.stringify({ type: "error", error: { type: "rate_limit_error", message: "x" } }), {
        status: 429,
        headers: { "retry-after": "120" },
      });
    let openAiAnswer: () => Response = () => openAiText("gpt");
    const proxy = await startProxy({
      router: { config: twoWay, clock },
      handler: (request) => (request.url === ANTHROPIC_MESSAGES ? claudeAnswer() : openAiAnswer()),
    });
    await proxy.chat(ask("duo"));
    expect(proxy.http.requests.map((r) => r.url)).toEqual([ANTHROPIC_MESSAGES, RESPONSES_URL]);
    await proxy.chat(ask("duo"));
    expect(proxy.http.requests.at(-1)!.url).toBe(RESPONSES_URL);
    expect(proxy.http.requests).toHaveLength(3);

    claudeAnswer = () => claudeMessage("explicit");
    const explicit = await proxy.chat({ model: "claude-opus-5-6", messages: [{ role: "user", content: "x" }] });
    expect((await explicit.json()).choices[0].message.content).toBe("explicit");

    clock.advance(121_000);
    await proxy.chat(ask("duo"));
    expect(proxy.http.requests.at(-1)!.url).toBe(ANTHROPIC_MESSAGES);

    const usage = () => jsonResponse({ type: "error", error: { type: "rate_limit_error", message: "You have reached your usage limit." } }, 429);
    claudeAnswer = usage;
    await proxy.chat(ask("duo"));
    clock.advance(59 * 60_000);
    const before = proxy.http.requests.length;
    await proxy.chat(ask("duo"));
    expect(proxy.http.requests.slice(before).map((r) => r.url)).toEqual([RESPONSES_URL]);
    clock.advance(2 * 60_000);

    claudeAnswer = () => jsonResponse({ type: "error", error: { type: "rate_limit_error", message: "busy" } }, 429);
    await proxy.chat(ask("duo"));
    clock.advance(61_000);
    claudeAnswer = () => claudeMessage("back");
    expect((await (await proxy.chat(ask("duo"))).json()).choices[0].message.content).toBe("back");

    claudeAnswer = () => jsonResponse({ type: "error", error: { type: "authentication_error", message: "x" } }, 401);
    await proxy.chat(ask("duo"));
    clock.advance(4 * 60_000);
    const signedOut = proxy.http.requests.length;
    await proxy.chat(ask("duo"));
    expect(proxy.http.requests.slice(signedOut).map((r) => r.url)).toEqual([RESPONSES_URL]);
    clock.advance(2 * 60_000);

    openAiAnswer = () => jsonResponse({ error: { type: "usage_limit_reached", code: "usage_limit_reached", message: "limit" } }, 429);
    expect((await proxy.send("/v1/responses", { model: "gpt-6.2-sol", input: "x" })).status).toBe(429);
    claudeAnswer = () => claudeMessage("claude while gpt cools");
    const onReverse = proxy.http.requests.length;
    await proxy.chat(ask("reverse"));
    expect(proxy.http.requests.slice(onReverse).map((r) => r.url)).toEqual([ANTHROPIC_MESSAGES]);

    clock.advance(61 * 60_000);
    claudeAnswer = () => jsonResponse({ type: "error", error: { type: "rate_limit_error", message: "x" } }, 429);
    expect((await proxy.send("/v1/messages", { model: "claude-opus-5-6", messages: [] })).status).toBe(429);
    openAiAnswer = () => openAiText("gpt again");
    const afterPassthrough = proxy.http.requests.length;
    await proxy.chat(ask("duo"));
    expect(proxy.http.requests.slice(afterPassthrough).map((r) => r.url)).toEqual([RESPONSES_URL]);
  });

  it("R6 answers when no candidate can take the request", async () => {
    const clock = fakeClock();
    const proxy = await startProxy({
      router: { config: twoWay, clock },
      handler: (request) =>
        request.url === ANTHROPIC_MESSAGES
          ? jsonResponse({ type: "error", error: { type: "overloaded_error", message: "busy" } }, 529)
          : jsonResponse({ error: { type: "server_error", message: "down" } }, 502),
    });
    const failed = await proxy.chat(ask("duo"));
    expect(failed.status).toBe(502);
    expect(proxy.http.requests).toHaveLength(2);

    const limited = await startProxy({
      router: { config: twoWay, clock },
      handler: (request) =>
        request.url === ANTHROPIC_MESSAGES
          ? new Response("{}", { status: 429, headers: { "retry-after": "30" } })
          : new Response("{}", { status: 429, headers: { "retry-after": "90" } }),
    });
    await limited.chat(ask("duo"));
    const cooling = await limited.chat(ask("duo"));
    expect(cooling.status).toBe(503);
    expect(cooling.headers.get("retry-after")).toBe("30");
    expect(limited.http.requests).toHaveLength(2);

    const mixed = await startProxy({
      router: { config: twoWay, clock },
      handler: (request) =>
        request.url === ANTHROPIC_MESSAGES
          ? new Response("{}", { status: 429, headers: { "retry-after": "300" } })
          : jsonResponse({ error: { type: "server_error", message: "down" } }, 502),
    });
    expect((await mixed.chat(ask("duo"))).status).toBe(502);
    mixed.http.requests.length = 0;
    const halfCooling = await mixed.chat(ask("duo"));
    expect(halfCooling.status).toBe(502);
    expect(mixed.http.requests.map((request) => request.url)).toEqual([RESPONSES_URL]);
  });

  it("R3 falls back when the Claude body or token fails before the answer", async () => {
    const cut = await startProxy({
      router: { config: twoWay },
      handler: (request) => {
        if (request.url !== ANTHROPIC_MESSAGES) return openAiText("fallback");
        const body = new ReadableStream({
          start(controller) {
            controller.enqueue(new TextEncoder().encode('{"id":"msg_1","content":['));
            controller.error(new TypeError("terminated"));
          },
        });
        return new Response(body, { status: 200, headers: { "content-type": "application/json" } });
      },
    });
    const afterCut = await cut.chat(ask("duo"));
    expect(afterCut.status).toBe(200);
    expect((await afterCut.json()).choices[0].message.content).toBe("fallback");
    await closeProxies();

    const withSolo = config({
      duo: { candidates: [{ model: "claude-opus-5-6", effort: "medium" }, { model: "gpt-6.3-astra", effort: "high" }] },
      solo: { candidates: [{ model: "claude-sonnet-5-6" }] },
    });
    for (const failure of [new OAuthError("refresh failed", "http_503"), new TypeError("fetch failed")]) {
      const proxy = await startProxy({
        router: { config: withSolo },
        claudeTokens: { getAccessToken: async () => Promise.reject(failure) },
        handler: () => openAiText("fallback"),
      });
      const response = await proxy.chat(ask("duo"));
      expect((await response.json()).choices[0].message.content).toBe("fallback");
      const alone = await proxy.chat(ask("solo"));
      expect(alone.status).toBe(502);
      await closeProxies();
    }
    const signedOut = await startProxy({
      router: { config: withSolo },
      claudeTokens: { getAccessToken: async () => Promise.reject(new OAuthError("sign in again", "login_required")) },
      handler: () => openAiText("fallback"),
    });
    expect((await signedOut.chat({ model: "claude-opus-5-6", messages: [{ role: "user", content: "hi" }] })).status).toBe(401);
    expect((await signedOut.send("/v1/route", { profile: "duo" }).then((r) => r.json())).provider).toBe("openai");
  });

  it("R5 a 429 cools the model that answered it", async () => {
    const clock = fakeClock();
    const gpt = config({
      big: { candidates: [{ model: "gpt-6.2-sol" }, { model: "gpt-6-luna" }] },
      small: { candidates: [{ model: "gpt-6-luna" }, { model: "claude-haiku-5-5" }] },
      claude: { candidates: [{ model: "claude-opus-5-6" }, { model: "claude-sonnet-5-6" }, { model: "gpt-6-luna" }] },
    });
    let rejected = false;
    const proxy = await startProxy({
      router: { config: gpt, clock },
      handler: async (request) => {
        const body = await sentBody(request);
        if (request.url === ANTHROPIC_MESSAGES) {
          if (body.model !== "claude-opus-5-6") return claudeMessage("claude");
          return new Response(JSON.stringify({ type: "error", error: { type: "rate_limit_error", message: "limit" } }), {
            status: 429,
            headers: rejected ? { "anthropic-ratelimit-unified-status": "rejected" } : {},
          });
        }
        if (body.model === "gpt-6.2-sol") {
          return jsonResponse({ error: { code: "subscription_sharing_usage_limit_exceeded", message: "Usage limit reached." } }, 429);
        }
        return openAiText("luna");
      },
    });
    const models = async () => Promise.all(proxy.http.requests.splice(0).map(async (request) => (await sentBody(request)).model));

    expect((await (await proxy.chat(ask("big"))).json()).choices[0].message.content).toBe("luna");
    expect(await models()).toEqual(["gpt-6.2-sol", "gpt-6-luna"]);
    await proxy.chat(ask("big"));
    expect(await models()).toEqual(["gpt-6-luna"]);
    await proxy.chat(ask("small"));
    expect(await models()).toEqual(["gpt-6-luna"]);
    clock.advance(61 * 60_000);
    await proxy.chat(ask("big"));
    expect(await models()).toEqual(["gpt-6.2-sol", "gpt-6-luna"]);

    await proxy.chat(ask("claude"));
    expect(await models()).toEqual(["claude-opus-5-6", "claude-sonnet-5-6"]);
    clock.advance(2 * 60_000);
    rejected = true;
    await proxy.chat(ask("claude"));
    expect(await models()).toEqual(["claude-opus-5-6", "gpt-6-luna"]);
    await proxy.chat(ask("claude"));
    expect(await models()).toEqual(["gpt-6-luna"]);
  });

  it("R5 a cooldown follows the upstream name of an alias", async () => {
    const clock = fakeClock();
    const aliased = config({
      alias: { candidates: [{ model: "cpxsol" }, { model: "gpt-6-luna" }] },
      full: { candidates: [{ model: "gpt-6.2-sol" }, { model: "gpt-6-luna" }] },
      opus: { candidates: [{ model: "claude-opus-5" }, { model: "gpt-6-luna" }] },
    });
    const proxy = await startProxy({
      router: { config: aliased, clock },
      handler: async (request) => {
        const body = await sentBody(request);
        if (body.model === "gpt-6.2-sol") {
          return jsonResponse({ error: { code: "subscription_sharing_usage_limit_exceeded", message: "Usage limit reached." } }, 429);
        }
        return request.url === ANTHROPIC_MESSAGES ? claudeMessage("claude") : openAiText("luna");
      },
    });
    const models = async () => Promise.all(proxy.http.requests.splice(0).map(async (request) => (await sentBody(request)).model));
    const route = async (profile: string) => (await (await proxy.send("/v1/route", { profile })).json()).model;

    await proxy.chat(ask("alias"));
    expect(await models()).toEqual(["gpt-6.2-sol", "gpt-6-luna"]);
    await proxy.chat(ask("alias"));
    expect(await models()).toEqual(["gpt-6-luna"]);
    expect(await route("alias")).toBe("gpt-6-luna");
    expect(await route("full")).toBe("gpt-6-luna");

    clock.advance(61 * 60_000);
    expect(await route("full")).toBe("gpt-6.2-sol");
    await proxy.send("/v1/route/report", { provider: "openai", outcome: "usage-limit", model: "cpxsol" });
    expect(await route("full")).toBe("gpt-6-luna");
    clock.advance(61 * 60_000);
    await proxy.send("/v1/route/report", { provider: "anthropic", outcome: "usage-limit", model: "cpxopus" });
    expect(await route("opus")).toBe("gpt-6-luna");
  });

  it("R5 a refused model or permission does not cool the subscription", async () => {
    const refusals = [
      () => jsonResponse({ type: "error", error: { type: "rate_limit_error", message: "Usage credits are required" } }, 429),
      () => jsonResponse({ type: "error", error: { type: "permission_error", message: "no access to this model" } }, 403),
    ];
    for (const refuse of refusals) {
      const proxy = await startProxy({
        router: { config: twoWay },
        handler: (request) => (request.url === ANTHROPIC_MESSAGES ? refuse() : openAiText("fallback")),
      });
      const response = await proxy.chat(ask("duo"));
      expect((await response.json()).choices[0].message.content).toBe("fallback");
      proxy.http.requests.length = 0;
      await proxy.chat(ask("duo"));
      expect(proxy.http.requests.map((request) => request.url)).toEqual([ANTHROPIC_MESSAGES, RESPONSES_URL]);
      await closeProxies();
    }

    const limited = await startProxy({
      router: { config: twoWay },
      handler: (request) =>
        request.url === ANTHROPIC_MESSAGES
          ? new Response(JSON.stringify({ type: "error", error: { type: "rate_limit_error", message: "Usage credits are required" } }), {
              status: 429,
              headers: { "anthropic-ratelimit-unified-status": "rejected" },
            })
          : openAiText("fallback"),
    });
    await limited.chat(ask("duo"));
    limited.http.requests.length = 0;
    await limited.chat(ask("duo"));
    expect(limited.http.requests.map((request) => request.url)).toEqual([RESPONSES_URL]);
  });

  it("R7 explicit models and aliases keep their upstream", async () => {
    const proxy = await startProxy({
      router: { config: twoWay },
      handler: (request) => (request.url === ANTHROPIC_MESSAGES ? claudeMessage("c") : openAiText("g")),
    });
    const cases: [string, string, string][] = [
      ["claude-sonnet-5-6", ANTHROPIC_MESSAGES, "claude-sonnet-5-6"],
      ["cpxopus", ANTHROPIC_MESSAGES, "claude-opus-5"],
      ["gpt-6.2-sol", RESPONSES_URL, "gpt-6.2-sol"],
      ["cpxluna", RESPONSES_URL, "gpt-6-luna"],
    ];
    for (const [model, url, upstream] of cases) {
      expect((await proxy.chat({ model, messages: [{ role: "user", content: "x" }] })).status).toBe(200);
      const request = proxy.http.requests.at(-1)!;
      expect(request.url).toBe(url);
      expect((await sentBody(request)).model).toBe(upstream);
    }
    expect(proxy.lines.some((line) => line.startsWith("route "))).toBe(false);
  });

  it("R9 lists the profiles as models", async () => {
    const proxy = await startProxy({
      handler: (request) =>
        request.url.startsWith("https://api.openai.com") ? jsonResponse({ models: [] }) : jsonResponse({ data: [] }),
    });
    const ids = (await (await proxy.send("/v1/models")).json()).data.map((model: { id: string }) => model.id);
    expect(ids).toEqual(expect.arrayContaining(["auto/review", "auto/coding", "auto/simple", "auto/classify"]));
  });

  it("R16 a project stays on its providers", async () => {
    const limited = parseRouterConfig({
      classifier: "on",
      profiles: {
        duo: { candidates: [{ model: "claude-opus-5-6" }, { model: "gpt-6.3-astra" }], high: [{ model: "claude-opus-5-6" }, { model: "gpt-6.3-astra" }] },
        claudeOnly: { candidates: [{ model: "claude-sonnet-5-6" }] },
      },
      projects: { "job-agent": { providers: ["openai"] }, private: { providers: ["anthropic"] } },
    });
    const proxy = await startProxy({
      router: { config: limited, wait: () => new Promise(() => {}) },
      handler: (request) => (request.url === ANTHROPIC_MESSAGES ? claudeMessage("c") : openAiText(JSON.stringify({ complexity: "low", risk: "low" }))),
    });
    const auto = await proxy.chat(ask("duo"));
    expect(auto.status).toBe(200);
    const urls = proxy.http.requests.map((request) => request.url);
    expect(urls.every((url) => url === RESPONSES_URL)).toBe(true);
    expect(urls).toHaveLength(2);

    const none = await proxy.chat(ask("claudeOnly"));
    expect(none.status).toBe(503);
    expect(none.headers.get("retry-after")).toBeNull();

    const routeByField = await (await proxy.send("/v1/route", { profile: "duo", project: "private" })).json();
    expect(routeByField.model).toBe("claude-opus-5-6");
    const routeByHeader = await (await proxy.send("/v1/route", { profile: "duo" })).json();
    expect(routeByHeader.model).toBe("gpt-6.3-astra");

    const before = proxy.http.requests.length;
    const explicit = await proxy.chat({ model: "claude-opus-5-6", messages: [{ role: "user", content: "x" }] });
    expect(explicit.status).toBe(200);
    expect(proxy.http.requests.slice(before).map((request) => request.url)).toEqual([ANTHROPIC_MESSAGES]);
  });

  it("R15 logs the route without prompt text", async () => {
    const proxy = await startProxy({
      router: { config: twoWay },
      handler: (request) =>
        request.url === ANTHROPIC_MESSAGES
          ? jsonResponse({ type: "error", error: { type: "overloaded_error", message: "busy" } }, 503)
          : openAiText("ok"),
    });
    await proxy.chat({ model: "auto/duo", messages: [{ role: "user", content: "secret prompt" }] });
    const route = proxy.lines.filter((line) => line.startsWith("route "));
    expect(route).toEqual(["route profile=duo tier=standard model=gpt-6.3-astra skipped=claude-opus-5-6"]);
    expect(proxy.lines.join("\n")).not.toContain("secret prompt");
    expect(proxy.records.map((record) => record.profile)).toEqual(["duo", "duo"]);
    expect(proxy.lines.some((line) => /^usage project=job-agent model=gpt-6\.3-astra in=/.test(line))).toBe(true);
  });

  it("R15 the journal entry carries the route", async () => {
    const claudeStatus = { value: 200 };
    const proxy = await startProxy({
      router: { config: twoWay },
      handler: (request) => {
        if (request.url !== ANTHROPIC_MESSAGES) return openAiText("ok");
        return claudeStatus.value === 200
          ? claudeMessage("ok")
          : jsonResponse({ type: "error", error: { type: "rate_limit_error", message: "slow down" } }, claudeStatus.value);
      },
    });
    const ask = async (model: string) => (await proxy.chat({ model, messages: [{ role: "user", content: "secret prompt" }] })).text();

    await ask("auto/duo");
    claudeStatus.value = 429;
    await ask("auto/duo");
    await ask("auto/duo");
    await ask("gpt-6-luna");

    const route = (record: UsageRecord) => [record.model, record.ok, record.profile, record.tier, record.skipped];
    expect(proxy.records.map(route)).toEqual([
      ["claude-opus-5-6", true, "duo", "standard", undefined],
      ["claude-opus-5-6", false, "duo", "standard", undefined],
      ["gpt-6.3-astra", true, "duo", "standard", ["claude-opus-5-6"]],
      ["gpt-6.3-astra", true, "duo", "standard", ["claude-opus-5-6"]],
      ["gpt-6-luna", true, undefined, undefined, undefined],
    ]);
    expect(JSON.stringify(proxy.records)).not.toContain("secret prompt");

    await proxy.send("/v1/route/report", { provider: "openai", outcome: "usage-limit" });
    expect((await proxy.chat({ model: "auto/duo" })).status).toBe(503);
    expect(proxy.records).toHaveLength(5);

    const signedOut = await startProxy({
      router: { config: twoWay },
      claudeTokens: { getAccessToken: async () => Promise.reject(new OAuthError("sign in again", "login_required")) },
      handler: () => openAiText("ok"),
    });
    await signedOut.chat({ model: "auto/duo" });
    expect(signedOut.records.map(route)).toEqual([
      ["claude-opus-5-6", false, "duo", "standard", undefined],
      ["gpt-6.3-astra", true, "duo", "standard", ["claude-opus-5-6"]],
    ]);
    expect(signedOut.records[0]).toMatchObject({ error: "401" });
  });
});
