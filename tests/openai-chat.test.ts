import { afterEach, describe, expect, it } from "vitest";
import { prepareChatRequest, type ChatRequest } from "../src/openai/chat-request.js";
import { completed, created, functionCallEvents, sse, textEvents } from "./support/openai.js";
import { closeProxies, sseData, startProxy } from "./support/openai-proxy.js";

afterEach(closeProxies);

const prepare = (request: Record<string, unknown>) =>
  prepareChatRequest({
    model: "gpt-6-luna",
    messages: [{ role: "user", content: "ping" }],
    ...request,
  } as unknown as ChatRequest).body as Record<string, any>;

const tool = (name: string) => ({
  type: "function",
  function: { name, description: `Runs ${name}`, parameters: { type: "object", properties: {} } },
});

describe("chat completions on a ChatGPT plan", () => {
  it("R13 sends the whole conversation with instructions and images", () => {
    const body = prepare({
      messages: [
        { role: "system", content: "Be brief." },
        { role: "developer", content: [{ type: "text", text: "Answer in Russian." }] },
        { role: "user", content: "first" },
        { role: "assistant", content: "second" },
        {
          role: "user",
          content: [
            { type: "text", text: "what is this?" },
            { type: "image_url", image_url: { url: "data:image/png;base64,AAAA", detail: "low" } },
          ],
        },
      ],
    });
    expect(body.instructions).toBe("Be brief.\n\nAnswer in Russian.");
    expect(body.input).toEqual([
      { role: "user", content: "first" },
      { role: "assistant", content: "second" },
      {
        role: "user",
        content: [
          { type: "input_text", text: "what is this?" },
          { type: "input_image", image_url: "data:image/png;base64,AAAA", detail: "low" },
        ],
      },
    ]);
  });

  it("R13 still sends a request made of instructions alone", () => {
    const body = prepare({ messages: [{ role: "system", content: "Say hi." }] });
    expect(body.input).toEqual([{ role: "developer", content: "Say hi." }]);
  });

  it("R14 round-trips tool calls under the client's names", async () => {
    const { chat, http } = await startProxy({
      handler: () =>
        sse([
          created,
          ...functionCallEvents("score", ['{"score"', ":5}"], 0),
          ...functionCallEvents("save", ["{}"], 1),
          completed(),
        ]),
    });
    const request = { tools: [tool("score"), tool("save")] };
    const completion = await (await chat(request)).json();
    const calls = [
      { id: "call_0", type: "function", function: { name: "score", arguments: '{"score":5}' } },
      { id: "call_1", type: "function", function: { name: "save", arguments: "{}" } },
    ];
    expect(completion.choices[0]).toMatchObject({
      message: { content: null, tool_calls: calls },
      finish_reason: "tool_calls",
    });

    const chunks = await sseData(await chat({ ...request, stream: true }));
    const streamed = ["", ""];
    const names: string[] = [];
    for (const call of chunks.flatMap((chunk) => chunk.choices[0].delta.tool_calls ?? [])) {
      if (call.function.name) names.push(call.function.name);
      streamed[call.index] += call.function.arguments;
    }
    expect(names).toEqual(["score", "save"]);
    expect(streamed).toEqual(['{"score":5}', "{}"]);
    expect(chunks.at(-1).choices[0].finish_reason).toBe("tool_calls");

    await chat({
      ...request,
      messages: [
        { role: "user", content: "score it" },
        completion.choices[0].message,
        { role: "tool", tool_call_id: "call_0", content: "saved" },
        { role: "tool", tool_call_id: "call_1", content: "ok" },
      ],
    });
    const followUp = await http.requests.at(-1)!.json();
    expect(followUp.tools).toMatchObject([{ type: "namespace", tools: [{ name: "score" }, { name: "save" }] }]);
    expect(followUp.input).toEqual([
      { role: "user", content: "score it" },
      { type: "function_call", call_id: "call_0", name: "score", arguments: '{"score":5}' },
      { type: "function_call", call_id: "call_1", name: "save", arguments: "{}" },
      { type: "function_call_output", call_id: "call_0", output: "saved" },
      { type: "function_call_output", call_id: "call_1", output: "ok" },
    ]);
  });

  it.each<[string, unknown, string | undefined, string[]]>([
    ["unset", undefined, undefined, ["score", "save"]],
    ["auto", "auto", "auto", ["score", "save"]],
    ["none", "none", "none", ["score", "save"]],
    ["required", "required", "required", ["score", "save"]],
    ["a forced function", { type: "function", function: { name: "save" } }, "required", ["save"]],
    [
      "allowed tools",
      { type: "allowed_tools", allowed_tools: { mode: "auto", tools: [{ type: "function", function: { name: "score" } }] } },
      "auto",
      ["score"],
    ],
  ])("R14 honours tool_choice: %s", (_name, choice, sent, offered) => {
    const body = prepare({ tools: [tool("score"), tool("save")], tool_choice: choice });
    expect(body.tool_choice).toBe(sent);
    expect(body.tools[0].tools.map((entry: { name: string }) => entry.name)).toEqual(offered);
  });

  it("R14 refuses a tool_choice that names an unknown function", async () => {
    const { chat, http } = await startProxy();
    const response = await chat({
      tools: [tool("score")],
      tool_choice: { type: "function", function: { name: "other" } },
    });
    expect(response.status).toBe(400);
    expect((await response.json()).error.message).toContain("other");
    expect(http.requests).toHaveLength(0);
  });

  it("R15 returns JSON for response_format", async () => {
    const schema = { type: "object", properties: { answer: { type: "number" } } };
    const { chat, http } = await startProxy({
      handler: () =>
        sse([
          created,
          ...textEvents(["Let me count."], 0, "commentary"),
          ...textEvents(['{"answer"', ":4}"], 1),
          completed(),
        ]),
    });
    const strictless = await chat({ response_format: { type: "json_schema", json_schema: { name: "sum", schema } } });
    expect(JSON.parse((await strictless.json()).choices[0].message.content)).toEqual({ answer: 4 });
    expect((await http.requests[0]!.json()).text.format).toEqual({
      type: "json_schema",
      name: "sum",
      schema,
      strict: false,
    });

    const plain = await chat({ response_format: { type: "json_object" } });
    expect(JSON.parse((await plain.json()).choices[0].message.content)).toEqual({ answer: 4 });
    const sent = await http.requests[1]!.json();
    expect(sent.text.format).toEqual({ type: "json_object" });
    expect(sent.input.at(-1)).toEqual({ role: "developer", content: "Respond with a JSON object." });
  });

  it("R16 drops unsupported parameters and logs their names", async () => {
    const { chat, http, lines } = await startProxy();
    const response = await chat({ temperature: 0.123, max_tokens: 50, user: "secret-user", reasoning_effort: "low" });
    expect(response.status).toBe(200);
    const body = await http.requests[0]!.json();
    expect(Object.keys(body).sort()).toEqual(["input", "model", "reasoning", "store", "stream"]);
    expect(body.reasoning).toEqual({ effort: "low" });
    expect(lines).toContain("dropped model=gpt-6-luna parameters=temperature,max_tokens,user");
    expect(lines.join("\n")).not.toMatch(/0\.123|secret-user/);
  });

  it("R17 maps web_search_options and returns citations", async () => {
    const citation = { type: "url_citation", start_index: 4, end_index: 9, title: "Node.js", url: "https://nodejs.org" };
    const { chat, http } = await startProxy({
      handler: () =>
        sse([
          created,
          ...textEvents(["Searching."], 0, "commentary"),
          { type: "response.output_text.delta", output_index: 1, content_index: 0, delta: "Hm. " },
          { type: "response.output_text.delta", output_index: 1, content_index: 1, delta: "See nodejs" },
          { type: "response.output_text.annotation.added", output_index: 1, content_index: 1, annotation: citation },
          completed(),
        ]),
    });
    const options = {
      web_search_options: {
        search_context_size: "low",
        user_location: { type: "approximate", approximate: { country: "PT" } },
      },
    };
    const { message } = (await (await chat(options)).json()).choices[0];
    const expected = [
      { type: "url_citation", url_citation: { start_index: 20, end_index: 25, title: "Node.js", url: "https://nodejs.org" } },
    ];
    expect(message.annotations).toEqual(expected);
    expect(message.content.slice(20, 25)).toBe("nodej");
    expect((await http.requests[0]!.json()).tools).toEqual([
      { type: "web_search", search_context_size: "low", user_location: { type: "approximate", country: "PT" } },
    ]);

    const chunks = await sseData(await chat({ ...options, stream: true }));
    expect(chunks.flatMap((chunk) => chunk.choices[0].delta.annotations ?? [])).toEqual(expected);
  });
});
