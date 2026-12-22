import { describe, expect, it } from "vitest";
import { generateProxyKey, hashProxyKey, verifyProxyKey } from "../src/keys.js";

// Checks that a key works only against its own hash.
describe("a proxy key", () => {
  it("is not accepted for another key's hash", () => {
    expect(verifyProxyKey(generateProxyKey(), hashProxyKey(generateProxyKey()))).toBe(false);
  });
});
