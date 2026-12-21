import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ClaudeSession } from "../src/auth/claude-session.js";
import { applyClaudeCodePreset, FileConfigStore } from "../src/config.js";

let directory: string;
let configs: FileConfigStore;
beforeEach(async () => {
  directory = await mkdtemp(join(tmpdir(), "llm-proxy-claude-"));
  configs = new FileConfigStore(directory);
});
afterEach(() => rm(directory, { recursive: true, force: true }));

const signIn = async () => configs.save(applyClaudeCodePreset(await configs.load(), { manual: false }));
const provider = { getAccessToken: async () => "claude-token" };

describe("Claude session of a running proxy", () => {
  it("picks up a sign-in made after the start", async () => {
    const createProvider = vi.fn(async () => provider);
    const session = new ClaudeSession(configs, createProvider);
    await expect(session.getAccessToken()).rejects.toMatchObject({ code: "login_required" });

    await signIn();
    expect(await session.getAccessToken()).toBe("claude-token");
    expect(await session.getAccessToken()).toBe("claude-token");
    expect(createProvider).toHaveBeenCalledTimes(1);
  });

  it("creates one provider for concurrent requests", async () => {
    await signIn();
    const createProvider = vi.fn(async () => provider);
    const session = new ClaudeSession(configs, createProvider);
    await Promise.all([session.getAccessToken(), session.getAccessToken(), session.getAccessToken()]);
    expect(createProvider).toHaveBeenCalledTimes(1);
  });

  it("tries again after a failed connection", async () => {
    await signIn();
    const createProvider = vi.fn(async () => provider).mockRejectedValueOnce(new Error("discovery failed"));
    const session = new ClaudeSession(configs, createProvider);
    await expect(session.connect()).rejects.toThrow("discovery failed");
    expect(await session.getAccessToken()).toBe("claude-token");
  });
});
