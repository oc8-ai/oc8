import { describe, expect, it } from "vitest";

import { oneVisibleLine, visibleText } from "./visible-text";

describe("visibleText", () => {
  // The cases of the backend's own test (`tests/channels/test_shown.py`): one rule.
  it.each([
    ["5\u202e001 EUR", "5[U+202E]001 EUR"],
    ["pay\u200bpal", "pay[U+200B]pal"],
    ["a\u200db", "a[U+200D]b"],
    ["a\ufe0fb", "a[U+FE0F]b"],
    ["a\u3164b", "a[U+3164]b"],
    ["a\u0000b\u001b", "a[U+0000]b[U+001B]"],
    ["a\ud800", "a[U+D800]"],
    ["a\u2028b\u0085c", "a[U+2028]b[U+0085]c"],
    ["5+\ufe0f5", "5+[U+FE0F]5"],
    ["a\ufe0f\u200db", "a[U+FE0F][U+200D]b"],
    ["\u00a9\u200d\u00a9", "\u00a9[U+200D]\u00a9"],
    ["a\u2065\ufff0\u{e0080}", "a[U+2065][U+FFF0][U+E0080]"],
    ["\u05e9\u05dc! \u200f100-200", "\u05e9\u05dc! [U+200F]100-200"],
    ["\u0627\u200f12-34", "\u0627[U+200F]12-34"],
    ["abc\u200e", "abc[U+200E]"],
    ["\u0e01\u200bA", "\u0e01[U+200B]A"],
    ["isolate \u2066a\u2069", "isolate [U+2066]a[U+2069]"],
    ["soft\u00adhyphen", "soft[U+00AD]hyphen"],
  ])("shows what would hide or turn a text: %j", (text, shown) => {
    expect(visibleText(text)).toBe(shown);
    expect(visibleText(shown)).toBe(shown);
  });

  it.each([
    "\u{1f469}\u200d\u2695\ufe0f and \u{1f468}\u200d\u{1f469}\u200d\u{1f467}",
    "\u2764\ufe0f 1\ufe0f\u20e3 \u2139\ufe0f \u{1f44d}\u{1f3fd} \u{1f1e9}\u{1f1ea}",
    "\u{1f3f4}\u{e0067}\u{e0062}\u{e0065}\u{e006e}\u{e0067}\u{e007f}",
    "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
    "\u0915\u094d\u200d\u0937",
    "\u845b\u{e0100}",
    "\u05e9\u05dc\u05d5\u05dd\u200f 100",
    "\u061c\u0633\u0644\u0627\u0645 \u200f\u0633",
    "\u0e2a\u0e27\u0e31\u0e2a\u200b\u0e14\u0e35",
    "\u303d\ufe0f \u00a9\ufe0f \u{1f642}\u200d\u2194\ufe0f",
    "Gr\u00fc\u00dfe\tan\u00a0alle\nzweite Zeile, 1.940 €",
  ])("leaves what a person writes: %j", (text) => {
    expect(visibleText(text)).toBe(text);
  });

  it("says how much of nothing pushes a text out of sight", () => {
    expect(visibleText(`a${"\n".repeat(300)}b`)).toBe("a\n[300 line breaks]\nb");
    expect(visibleText(`a${" ".repeat(80)}b`)).toBe("a[80 spaces]b");
    expect(visibleText("a\n \n\t\n\nb")).toBe("a\n[4 line breaks]\nb");
    expect(visibleText("a\n\n\nb")).toBe("a\n\n\nb");
    expect(visibleText("a\r\nb\rc")).toBe("a\nb\nc");
  });

  it("changes nothing more the second time", () => {
    const once = visibleText(`x\u202e\u200b${"\n".repeat(9)}y`);
    expect(visibleText(once)).toBe(once);
  });

  it("puts a title on one line", () => {
    expect(oneVisibleLine("change Odoo\n\n(upd\u200bate)")).toBe("change Odoo (upd[U+200B]ate)");
  });
});
