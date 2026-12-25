import { afterEach, expect, it } from "vitest";
import { completed, created, sse, textEvents } from "./support/openai.js";
import { closeProxies, RESPONSES_URL, startProxy } from "./support/openai-proxy.js";

afterEach(closeProxies);

const FOUND = "Python 3.15.3, https://www.python.org/downloads/";
const commands = { search_query: [{ q: "latest stable python" }], response_length: "short" };
const codexSearch = {
  id: "01a2af6b-18b0-79a1-b20e-f042c9bc73c3",
  model: "gpt-6.2-sol",
  input: [{ type: "message", role: "user", content: [{ type: "input_text", text: "private conversation" }] }],
  commands,
  settings: { allowed_callers: ["direct"], external_web_access: true },
  max_output_tokens: 10000,
};
const search = {
  type: "response.output_item.done",
  output_index: 0,
  item: { type: "web_search_call", id: "ws_1", status: "completed", action: { type: "search", query: "python" } },
};
const found = () => sse([created, search, ...textEvents(["Python 3.15.3, ", "https://www.python.org/downloads/"], 1), completed()]);

it("R1 answers a Codex search with the text found", async () => {
  const { send, http } = await startProxy({ handler: found });
  for (const [path, model] of [["/v1/alpha/search", "gpt-6.2-sol"], ["/alpha/search", "cpxsol"]] as const) {
    const response = await send(path, { ...codexSearch, model });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ output: FOUND });
  }
  expect(http.requests.map((request) => request.url)).toEqual([RESPONSES_URL, RESPONSES_URL]);
  for (const request of http.requests) expect((await request.json()).model).toBe("gpt-6.2-sol");
});

it("R2 sends only the commands to the hosted search", async () => {
  const { send, http, lines } = await startProxy({ handler: found });
  await send("/v1/alpha/search", codexSearch);
  expect(await http.requests[0]!.json()).toEqual({
    model: "gpt-6.2-sol",
    instructions: expect.any(String),
    input: [{ role: "user", content: JSON.stringify(commands) }],
    reasoning: { effort: "low" },
    tools: [{ type: "web_search", external_web_access: true }],
    tool_choice: "required",
    store: false,
    stream: true,
  });
  expect(lines.join("\n")).not.toContain("latest stable python");
});

it("R3 keeps the limits the client put on the search", async () => {
  const { send, http } = await startProxy({ handler: found });
  const live = { external_web_access: true };
  const cached = { external_web_access: false };
  const indexed = { external_web_access: true, indexed_web_access: true };
  const scope = {
    filters: { allowed_domains: ["docs.python.org"] },
    user_location: { type: "approximate", country: "GE" },
    search_context_size: "low",
  };
  const cases: [Record<string, unknown> | undefined, Record<string, unknown>][] = [
    [undefined, {}],
    [{ external_web_access: true }, live],
    [{ external_web_access: "live" }, live],
    [{ external_web_access: false }, cached],
    [{ external_web_access: "cached" }, cached],
    [{ external_web_access: "indexed" }, indexed],
    [{ external_web_access: false, ...scope }, { ...cached, ...scope }],
  ];
  for (const [settings, tool] of cases) {
    await send("/v1/alpha/search", { ...codexSearch, settings });
    expect((await http.requests.at(-1)!.json()).tools).toEqual([{ type: "web_search", ...tool }]);
  }
});

it("R4 refuses a search it cannot run", async () => {
  const { send, http } = await startProxy({ handler: found });
  const refusals = [
    [{ commands: undefined }, "commands"],
    [{ commands: {} }, "commands"],
    [{ commands: ["python"] }, "commands"],
    [{ commands: { response_length: "short" } }, "commands"],
    [{ settings: { external_web_access: "unheard-of" } }, "settings"],
    [{ settings: "cached" }, "settings"],
    [{ settings: ["cached"] }, "settings"],
    [{ model: "claude-opus-5" }, "model"],
  ] as const;
  for (const [change, param] of refusals) {
    const response = await send("/v1/alpha/search", { ...codexSearch, ...change });
    expect(response.status).toBe(400);
    expect((await response.json()).error.param).toBe(param);
  }
  expect(http.requests).toHaveLength(0);
});

it("R5 says when a search was cut short", async () => {
  const cut = { ...completed({ incomplete_details: { reason: "content_filter" } }), type: "response.incomplete" };
  const { send } = await startProxy({ handler: () => sse([created, cut]) });
  const response = await send("/v1/alpha/search", codexSearch);
  expect((await response.json()).output).toBe("The search was cut short: content_filter.");
});
