import { afterEach, describe, expect, it } from "vitest";
import { closeProxies, startProxy } from "./support/openai-proxy.js";
import { fakeClock } from "./support/stubs.js";
import { ANTHROPIC_MESSAGES, claudeRating, sentBody } from "./support/router.js";
import { parseRouterConfig } from "../src/router/profiles.js";

afterEach(closeProxies);

const profiles = {
  review: {
    candidates: [{ model: "claude-opus-5-6", effort: "medium" }, { model: "gpt-6.3-astra", effort: "medium" }],
    high: [{ model: "claude-opus-5-6", effort: "high" }, { model: "gpt-6.3-astra", effort: "high" }],
  },
  sonnet: { candidates: [{ model: "claude-sonnet-5-6" }] },
};

describe("/v1/route", () => {
  it("R13 tells an agent runtime what to start", async () => {
    const clock = fakeClock();
    const proxy = await startProxy({
      router: { config: parseRouterConfig({ classifier: "on", profiles }), clock, wait: () => new Promise(() => {}) },
      handler: () => claudeRating({ complexity: "high", risk: "low" }),
    });
    const route = async (body: unknown) => {
      const response = await proxy.send("/v1/route", body);
      return { status: response.status, body: response.status === 204 ? null : await response.json(), headers: response.headers };
    };

    const first = await route({ profile: "review" });
    expect(first.status).toBe(200);
    expect(first.body).toMatchObject({ provider: "anthropic", model: "claude-opus-5-6", effort: "medium", runtime: "claude", tier: "standard" });
    expect(typeof first.body.decision_id).toBe("string");
    expect(proxy.http.requests).toHaveLength(0);

    expect((await route({ profile: "review", runtimes: ["codex"] })).body).toMatchObject({ provider: "openai", runtime: "codex", model: "gpt-6.3-astra" });
    expect((await route({ profile: "review", avoid_providers: ["anthropic"] })).body.model).toBe("gpt-6.3-astra");

    const rated = await route({ profile: "review", text: "a PR that changes token refresh" });
    expect(rated.body).toMatchObject({ tier: "high", effort: "high" });
    expect(JSON.stringify(await sentBody(proxy.http.requests[0]!))).toContain("a PR that changes token refresh");
    expect(proxy.http.requests[0]!.url).toBe(ANTHROPIC_MESSAGES);

    await proxy.send("/v1/route/report", { provider: "anthropic", outcome: "usage-limit", reset_at: (clock.now() + 600_000) / 1000 });
    expect((await route({ profile: "review" })).body.model).toBe("gpt-6.3-astra");
    const none = await route({ profile: "review", runtimes: ["claude"] });
    expect(none.status).toBe(503);
    expect(none.body.retry_after).toBe(600);
    expect(none.headers.get("retry-after")).toBe("600");
    expect((await route({ profile: "review", runtimes: ["codex"], avoid_providers: ["openai"] })).status).toBe(503);

    for (const bad of [{}, { profile: "nope" }, { profile: "review", runtimes: ["cursor"] }, { profile: "review", avoid_providers: "openai" }, { profile: "review", text: 3 }, { profile: "review", project: "two words" }, { profile: "review", project: "" }]) {
      expect((await route(bad)).status).toBe(400);
    }
    const noKey = await proxy.send("/v1/route", { profile: "review" }, { headers: { "content-type": "application/json" } });
    expect(noKey.status).toBe(401);
  });

  it("R14 takes a limit reported by a runtime", async () => {
    const clock = fakeClock();
    const proxy = await startProxy({ router: { config: parseRouterConfig({ classifier: "off", profiles }), clock } });
    const report = (body: unknown) => proxy.send("/v1/route/report", body);
    const model = async () => (await (await proxy.send("/v1/route", { profile: "review" })).json()).model;

    expect((await report({ provider: "anthropic", outcome: "usage-limit" })).status).toBe(204);
    expect(await model()).toBe("gpt-6.3-astra");
    clock.advance(59 * 60_000);
    expect(await model()).toBe("gpt-6.3-astra");
    clock.advance(2 * 60_000);
    expect(await model()).toBe("claude-opus-5-6");

    expect((await report({ provider: "anthropic", outcome: "usage-limit", reset_at: new Date(clock.now() + 30_000).toISOString() })).status).toBe(204);
    expect(await model()).toBe("gpt-6.3-astra");
    clock.advance(31_000);
    expect(await model()).toBe("claude-opus-5-6");

    expect((await report({ provider: "anthropic", outcome: "signed-out" })).status).toBe(204);
    expect(await model()).toBe("gpt-6.3-astra");
    clock.advance(5 * 60_000 + 1);
    expect(await model()).toBe("claude-opus-5-6");

    expect((await report({ provider: "anthropic", outcome: "usage-limit", reset_at: new Date(clock.now() - 60_000).toISOString() })).status).toBe(204);
    expect(await model()).toBe("claude-opus-5-6");
    expect((await report({ provider: "anthropic", outcome: "usage-limit", reset_at: (clock.now() + 45_000) / 1000 })).status).toBe(204);
    expect(await model()).toBe("gpt-6.3-astra");
    clock.advance(46_000);
    expect(await model()).toBe("claude-opus-5-6");

    expect((await report({ provider: "anthropic", outcome: "usage-limit", model: "claude-opus-5-6" })).status).toBe(204);
    expect(await model()).toBe("gpt-6.3-astra");
    expect((await (await proxy.send("/v1/route", { profile: "sonnet" })).json()).model).toBe("claude-sonnet-5-6");
    clock.advance(61 * 60_000);
    expect(await model()).toBe("claude-opus-5-6");

    for (const bad of [{ provider: "openai", outcome: "usage-limit", model: "" }, { provider: "openai", outcome: "usage-limit", model: 5 }, {}, { provider: "deepseek", outcome: "usage-limit" }, { provider: "openai", outcome: "tired" }, { provider: "openai", outcome: "usage-limit", reset_at: "soon" }, { provider: "openai", outcome: "usage-limit", reset_at: "1" }]) {
      expect((await report(bad)).status).toBe(400);
    }
  });
});
