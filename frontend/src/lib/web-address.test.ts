import { describe, expect, it } from "vitest";

import { isWebAddress } from "@/lib/web-address";

describe("isWebAddress", () => {
  it.each(["https://erp.example.com/1", "http://erp.example.com", "HTTPS://erp.example.com"])(
    "takes %s",
    (address) => expect(isWebAddress(address)).toBe(true),
  );

  it.each([
    "javascript:alert(1)",
    " javascript:alert(1)",
    "java\nscript:alert(1)",
    "data:text/html,x",
    "file:///etc/passwd",
    "/agents",
    "word",
    "",
    null,
    undefined,
    7,
  ])("leaves %j", (address) => expect(isWebAddress(address)).toBe(false));

  it("takes a page of the app only where it is asked to", () => {
    expect(isWebAddress("/agents", "https://oc8.example.com")).toBe(true);
    expect(isWebAddress("javascript:alert(1)", "https://oc8.example.com")).toBe(false);
  });
});
