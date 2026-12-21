import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

it("R26 documents the ChatGPT plan setup", () => {
  const read = (name: string) => readFileSync(new URL(`../${name}`, import.meta.url), "utf8");
  const setup = read("AGENT_SETUP.md");
  for (const text of [setup, read("README.md")]) {
    expect(text).toContain("openai login");
    expect(text).toContain("cpxsol");
    expect(text).toContain("https://chatgpt.com/settings/usage");
  }
  expect(setup).toContain("https://openai.com/form/sign-in-with-chatgpt-interest/");
  expect(setup).toContain("ssh -L 1455:127.0.0.1:1455");
});
