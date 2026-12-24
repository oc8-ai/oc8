// A passed connection test says who the login is, when the capa's check
// told us (a bot's name): "Connection works: signed in as Helper."
import { describe, expect, it } from "vitest";

import { checkErrorText, checkOkText } from "@/components/connections/texts";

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

describe("a refused address", () => {
  const check = { ok: false, reason: "address_refused", detail: "never shown" } as const;

  it("names the operator's setting, not the address", () => {
    expect(checkErrorText(check, en)).toBe(
      "oc8 does not connect to this address: it cannot be found, or it is internal. The operator of oc8 can allow an internal address with OC8_OUTBOUND_ALLOWED_PRIVATE.",
    );
    expect(checkErrorText(check, de)).toBe(
      "oc8 verbindet sich nicht mit dieser Adresse: Sie ist nicht zu finden, oder sie ist intern. Eine interne Adresse kann der Betreiber von oc8 mit OC8_OUTBOUND_ALLOWED_PRIVATE erlauben.",
    );
  });
});

describe("a login that works but allows nothing", () => {
  const check = { ok: false, reason: "nothing_allowed", detail: null } as const;

  it("says that it works and what is missing", () => {
    expect(checkErrorText(check, en)).toBe(
      "The login works, but no area is chosen yet that agents can use. Choose at least one area.",
    );
    expect(checkErrorText(check, de)).toBe(
      "Der Zugang funktioniert, aber es ist noch kein Bereich gewählt, den Agenten nutzen können. Wähle mindestens einen Bereich.",
    );
  });
});
