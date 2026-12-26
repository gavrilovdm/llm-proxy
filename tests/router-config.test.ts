import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { afterEach } from "vitest";
import { mkdir } from "node:fs/promises";
import { DEFAULT_ROUTER_CONFIG, INVALID_ROUTER_CONFIG, loadRouterConfig, parseRouterConfig, SHIPPED_PROFILES } from "../src/router/profiles.js";
import { closeProxies, startProxy } from "./support/openai-proxy.js";
import { ANTHROPIC_MESSAGES, claudeMessage } from "./support/router.js";

afterEach(closeProxies);

describe("router.json", () => {
  it("R8 reads profiles from router.json and marks a bad file invalid", async () => {
    const dir = await mkdtemp(join(tmpdir(), "router-"));
    const warnings: string[] = [];
    const logger = { info: () => {}, warn: (line: string) => void warnings.push(line), error: () => {} };
    const path = join(dir, "router.json");

    expect(await loadRouterConfig(path, logger)).toBe(DEFAULT_ROUTER_CONFIG);
    expect(warnings).toEqual([]);

    await writeFile(
      path,
      JSON.stringify({
        classifier: "on",
        profiles: {
          review: { candidates: [{ model: "gpt-6.3-astra", effort: "high" }] },
          extraction: { candidates: [{ model: "claude-haiku-5-5" }], high: [{ model: "claude-sonnet-5-6" }] },
        },
      }),
    );
    const read = await loadRouterConfig(path, logger);
    expect(read.classifier).toBe("on");
    expect(read.profiles.review).toEqual({ candidates: [{ model: "gpt-6.3-astra", effort: "high" }] });
    expect(read.profiles.extraction?.high).toEqual([{ model: "claude-sonnet-5-6" }]);
    expect(read.profiles.coding).toEqual(SHIPPED_PROFILES.coding);

    for (const bad of ["not json", "[]", JSON.stringify({ classifier: "loud" }), JSON.stringify({ profiles: { x: { candidates: [] } } }), JSON.stringify({ profiles: { x: { candidates: [{ effort: "high" }] } } }), JSON.stringify({ projects: { a: { providers: ["deepseek"] } } }), JSON.stringify({ project: { a: { providers: ["openai"] } } }), JSON.stringify({ projects: { "job agent": { providers: ["openai"] } } })]) {
      await writeFile(path, bad);
      warnings.length = 0;
      expect(await loadRouterConfig(path, logger)).toBe(INVALID_ROUTER_CONFIG);
      expect(warnings).toHaveLength(1);
      expect(warnings[0]).toContain(path);
    }

    await writeFile(path, '{"profiles": {"secret-looking": ');
    warnings.length = 0;
    await loadRouterConfig(path, logger);
    expect(warnings[0]).toContain("not valid JSON");
    expect(warnings[0]).not.toContain("secret-looking");

    const unreadable = join(dir, "folder.json");
    await mkdir(unreadable);
    warnings.length = 0;
    expect((await loadRouterConfig(unreadable, logger)).invalid).toBe(true);
    expect(warnings[0]).toContain(unreadable);
    expect(DEFAULT_ROUTER_CONFIG.invalid).toBeUndefined();
  });

  it("R8 a bad router.json stops routing until it is fixed", async () => {
    const proxy = await startProxy({ router: { config: INVALID_ROUTER_CONFIG }, handler: () => claudeMessage("explicit") });
    const auto = await proxy.chat({ model: "auto/review", messages: [{ role: "user", content: "hi" }] });
    expect(auto.status).toBe(503);
    expect(auto.headers.get("retry-after")).toBeNull();
    expect((await auto.json()).error.message).toContain("router.json is not valid");
    const route = await proxy.send("/v1/route", { profile: "review" });
    expect(route.status).toBe(503);
    expect(proxy.http.requests).toHaveLength(0);

    const explicit = await proxy.chat({ model: "claude-opus-5-6", messages: [{ role: "user", content: "hi" }] });
    expect(explicit.status).toBe(200);
    expect(proxy.http.requests.map((request) => request.url)).toEqual([ANTHROPIC_MESSAGES]);
    expect(parseRouterConfig({}).invalid).toBeUndefined();
  });
});
