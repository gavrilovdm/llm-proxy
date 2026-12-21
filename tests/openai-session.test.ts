import { mkdtemp, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { FileOpenAiSessionStore } from "../src/openai/session-file.js";
import { OpenAiTokenProvider } from "../src/openai/token-provider.js";
import { memorySessions, signedInSession } from "./support/openai.js";
import { fakeClock, jsonResponse, stubHttp } from "./support/stubs.js";

const HOUR = 3_600_000;
let directory: string | null = null;

afterEach(async () => {
  if (directory) await rm(directory, { recursive: true, force: true });
  directory = null;
});

const refreshed = () =>
  jsonResponse({ access_token: "openai-access-2", refresh_token: "openai-refresh-2", expires_in: 3600 });

describe("ChatGPT session", () => {
  it("R4 stores the session readable by the owner only", async () => {
    directory = await mkdtemp(join(tmpdir(), "llm-proxy-openai-"));
    const store = new FileOpenAiSessionStore(directory);
    expect(await store.load()).toBeNull();
    const session = signedInSession(1);
    await store.save(session);
    expect((await stat(store.path)).mode & 0o777).toBe(0o600);
    expect(await store.load()).toEqual(session);
  });

  it("R5 refreshes once for concurrent requests", async () => {
    const clock = fakeClock();
    const sessions = memorySessions(signedInSession(clock.now() + 30_000));
    const http = stubHttp(async () => {
      await new Promise((resolve) => setTimeout(resolve, 5));
      return refreshed();
    });
    const provider = new OpenAiTokenProvider({ sessions, http, clock });
    const tokens = await Promise.all([1, 2, 3].map(() => provider.getAccessToken()));

    expect(tokens).toEqual(["openai-access-2", "openai-access-2", "openai-access-2"]);
    expect(http.requests).toHaveLength(1);
    expect(Object.fromEntries(new URLSearchParams(await http.requests[0]!.text()))).toEqual({
      grant_type: "refresh_token",
      client_id: "oaiapp_1",
      refresh_token: "openai-refresh-1",
      resource: "https://api.openai.com/v1",
    });
    expect(sessions.current?.tokens).toMatchObject({
      refreshToken: "openai-refresh-2",
      expiresAt: clock.now() + HOUR,
    });
  });

  it("R6 clears tokens only on a terminal refresh error", async () => {
    const clock = fakeClock();
    const expired = signedInSession(clock.now() - 1);

    const temporary = memorySessions(expired);
    const busy = stubHttp(() => jsonResponse({}, 503));
    await expect(
      new OpenAiTokenProvider({ sessions: temporary, http: busy, clock }).getAccessToken(),
    ).rejects.toMatchObject({ code: "http_503" });
    expect(temporary.current).toEqual(expired);

    const revoked = memorySessions(expired);
    const refused = stubHttp(() => jsonResponse({ error: "invalid_grant" }, 400));
    await expect(
      new OpenAiTokenProvider({ sessions: revoked, http: refused, clock }).getAccessToken(),
    ).rejects.toMatchObject({ code: "login_required", message: expect.stringContaining("llm-proxy openai login") });
    expect(revoked.current).toMatchObject({ tokens: null, clientId: "oaiapp_1", hostId: "urn:uuid:host-1" });
  });

  it("R8 picks up login and logout without a restart", async () => {
    const clock = fakeClock();
    directory = await mkdtemp(join(tmpdir(), "llm-proxy-openai-"));
    const sessions = new FileOpenAiSessionStore(directory);
    const provider = new OpenAiTokenProvider({ sessions, http: stubHttp(refreshed), clock });
    await expect(provider.getAccessToken()).rejects.toMatchObject({ code: "login_required" });

    await sessions.save(signedInSession(clock.now() + HOUR));
    expect(await provider.getAccessToken()).toBe("openai-access-1");

    await sessions.save({ ...(await sessions.load())!, tokens: null });
    await expect(provider.getAccessToken()).rejects.toMatchObject({ code: "login_required" });
  });

  it("R8 does not bring back a session signed out during a refresh", async () => {
    const clock = fakeClock();
    const sessions = memorySessions(signedInSession(clock.now() - 1));
    const http = stubHttp(async (request) => {
      if (request.url.endsWith("/revoke")) return new Response(null, { status: 200 });
      await sessions.save({ ...sessions.current!, tokens: null });
      return refreshed();
    });
    await expect(new OpenAiTokenProvider({ sessions, http, clock }).getAccessToken()).rejects.toMatchObject({
      code: "login_required",
    });
    expect(sessions.current?.tokens).toBeNull();
    expect(new URLSearchParams(await http.requests[1]!.text()).get("token")).toBe("openai-refresh-2");
  });

  it("R10 treats a damaged session file as signed out", async () => {
    directory = await mkdtemp(join(tmpdir(), "llm-proxy-openai-"));
    const sessions = new FileOpenAiSessionStore(directory);
    await writeFile(sessions.path, "{");
    await expect(
      new OpenAiTokenProvider({ sessions, http: stubHttp(refreshed), clock: fakeClock() }).getAccessToken(),
    ).rejects.toMatchObject({ code: "login_required", message: expect.stringContaining("damaged") });
  });
});
