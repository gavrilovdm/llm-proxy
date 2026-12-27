import { afterEach, describe, expect, it } from "vitest";
import { completed, created, functionCallEvents, sse, textEvents } from "./support/openai.js";
import { closeProxies, OPENAI_TOKEN, PROXY_KEY, RESPONSES_URL, sseData, startProxy } from "./support/openai-proxy.js";

afterEach(closeProxies);

const score = { type: "function", name: "score", parameters: { type: "object", properties: {} } };

describe("/v1/responses on a ChatGPT plan", () => {
  it("R18 serves the native responses format", async () => {
    const grouped = [{ type: "namespace", name: "client_tools", description: "", tools: [score] }];
    const { send, http } = await startProxy({
      handler: () =>
        sse([
          created,
          ...functionCallEvents("score", ["{}"], 0),
          ...textEvents(["done"], 1),
          completed({ tools: grouped }),
        ]),
    });
    const request = {
      model: "cpxsol",
      input: "hi",
      tools: [score, { type: "web_search" }],
      tool_choice: { type: "function", name: "score" },
      temperature: 1,
    };

    const whole = await send("/v1/responses", request);
    expect(whole.status).toBe(200);
    const body = await whole.json();
    expect(body).toMatchObject({ id: "resp_1", object: "response", status: "completed", tools: [score] });
    expect(body.output.map((item: { type: string }) => item.type)).toEqual(["function_call", "message"]);
    expect(body.output[0]).toMatchObject({ name: "score", call_id: "call_0" });
    expect(body.output[0]).not.toHaveProperty("namespace");

    expect(http.requests[0]!.url).toBe(RESPONSES_URL);
    const sent = await http.requests[0]!.json();
    expect(sent).toMatchObject({
      model: "gpt-6.2-sol",
      input: [{ role: "user", content: "hi" }],
      tools: [{ type: "namespace", tools: [score] }],
      tool_choice: "required",
      store: false,
      stream: true,
    });
    expect(sent).not.toHaveProperty("temperature");

    const streamed = await send("/v1/responses", { ...request, stream: true });
    expect(streamed.headers.get("content-type")).toContain("text/event-stream");
    const events = await sseData(streamed);
    expect(events[0].type).toBe("response.created");
    expect(events.at(-1)).toMatchObject({ type: "response.completed", response: { output: body.output } });
    expect(JSON.stringify(events)).not.toContain("client_tools");
  });

  it("R18 leaves the client's own namespaces and roles intact", async () => {
    const { send, http } = await startProxy();
    const own = { type: "namespace", name: "crm", description: "CRM", tools: [score] };
    await send("/v1/responses", {
      model: "gpt-6-luna",
      input: [{ role: "system", content: "Be brief." }, { role: "user", content: "hi" }],
      tools: [own],
    });
    expect(await http.requests[0]!.json()).toMatchObject({
      input: [{ role: "developer", content: "Be brief." }, { role: "user", content: "hi" }],
      tools: [own],
    });
  });

  it.each([true, false])("keeps the session of Codex on its way to OpenAI and back (stream: %s)", async (stream) => {
    const { send, http, lines } = await startProxy({
      handler: () => {
        const answer = sse([created, ...textEvents(["done"]), completed()]);
        answer.headers.set("x-codex-turn-state", "turn-2");
        answer.headers.set("set-cookie", "upstream=1");
        return answer;
      },
    });
    const session = {
      "session-id": "thread-1",
      "thread-id": "thread-1",
      "x-client-request-id": "thread-1",
      "x-codex-window-id": "thread-1:0",
      "x-codex-turn-state": "turn-1",
    };
    const response = await send("/v1/responses", { model: "gpt-6.2-sol", input: "hi", stream }, {
      headers: {
        ...session,
        authorization: `Bearer ${PROXY_KEY}`,
        cookie: "client=1",
        "x-cpx-project": "hub-roles",
        "x-codex-turn-metadata": "{}",
      },
    });

    expect(response.status).toBe(200);
    expect(response.headers.get("x-codex-turn-state")).toBe("turn-2");
    expect(response.headers.has("set-cookie")).toBe(false);
    expect(Object.fromEntries(http.requests[0]!.headers)).toEqual({
      ...session,
      authorization: `Bearer ${OPENAI_TOKEN}`,
      "content-type": "application/json",
      accept: "text/event-stream",
    });
    expect(lines.join("\n")).not.toContain("turn-");
  });

  it("sends no session headers when the client has none", async () => {
    const { send, http } = await startProxy();
    const response = await send("/v1/responses", { model: "gpt-6.2-sol", input: "hi" });
    expect(response.headers.has("x-codex-turn-state")).toBe(false);
    expect([...http.requests[0]!.headers.keys()].sort()).toEqual(["accept", "authorization", "content-type"]);
  });

  it("R19 refuses stateful and non-gpt requests", async () => {
    const { send, http } = await startProxy();
    const refused: Record<string, unknown> = {
      previous_response_id: "resp_0",
      conversation: "conv_0",
      background: true,
      model: "cpxsonnet",
    };
    for (const [param, value] of Object.entries(refused)) {
      const response = await send("/v1/responses", { model: "gpt-6-luna", input: "hi", [param]: value });
      expect(response.status).toBe(400);
      expect((await response.json()).error).toMatchObject({ type: "invalid_request_error", param });
    }
    expect(http.requests).toHaveLength(0);
  });
});
