// A passed connection test says who the login is, when the capa's check
// told us (a bot's name): "Connection works: signed in as Helper."
import { describe, expect, it } from "vitest";

import { checkOkText } from "@/components/connections/texts";

const en = (text: string) => text;
const de = (_en: string, text?: string) => text ?? _en;

describe("a passed connection check", () => {
  it("names the login when the check gave a label", () => {
    const result = { ok: true, reason: null, detail: null, label: "Helper (Acme)" };
    expect(checkOkText(result, en)).toBe("Connection works: signed in as Helper (Acme).");
    expect(checkOkText(result, de)).toBe("Verbindung funktioniert: angemeldet als Helper (Acme).");
  });

  it("says only that it works without one", () => {
    expect(checkOkText({ ok: true, reason: null, detail: null }, en)).toBe("Connection works.");
    expect(checkOkText({ ok: true, reason: null, detail: null, label: "" }, en)).toBe(
      "Connection works.",
    );
  });
});
