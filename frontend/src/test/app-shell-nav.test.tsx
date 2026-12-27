import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// `useCan()` deliberately answers TRUE while `/governance`'s permissions
// query is still in flight -- otherwise every admin's sidebar would flash
// empty on cold load. For an item most callers do NOT hold (`/statistics`
// and `/audit` share `_NOT_VIEWABLE_BY_DEFAULT` on the backend), that same
// optimism means the link renders, then disappears once the real answer
// lands -- a visible flash rather than a silent absence. `strict: true`
// routes the item through `useMay()` instead, which fails safe (hidden)
// during that same window. See the `NavLink.strict` doc comment in
// app-shell.tsx for the full rationale and `/audit`'s prior art.
//
// There is no exported nav-link array to import and inspect directly --
// the list is built inline inside `AppShell()` -- so this reads the source
// itself, the same pattern `departments-guardrails.test.tsx`'s "guardrail
// preset picker identity" test uses for an equivalent structural check.
describe("app-shell nav: strict-hide for not-viewable-by-default items", () => {
  const src = readFileSync(join(process.cwd(), "src/components/app-shell.tsx"), "utf-8");

  function entryFor(to: string): string {
    const marker = `to: "${to}",`;
    const start = src.indexOf(marker);
    expect(start, `no nav entry found for ${to}`).toBeGreaterThan(-1);
    const end = src.indexOf("},", start);
    return src.slice(start, end);
  }

  it("/statistics sets strict: true, matching /audit's fail-safe-hide precedent", () => {
    expect(entryFor("/statistics")).toContain("strict: true");
  });

  // Most members of a self-made role do not hold `world:view`.
  it("/overview sets strict: true", () => {
    expect(entryFor("/overview")).toContain("strict: true");
  });

  it("/audit still sets strict: true (the precedent this mirrors)", () => {
    expect(entryFor("/audit")).toContain("strict: true");
  });
});

describe("app-shell nav: TP3 restructuring", () => {
  const src = readFileSync(join(process.cwd(), "src/components/app-shell.tsx"), "utf-8");

  it("no longer has a /chat nav entry", () => {
    expect(src).not.toContain('to: "/chat"');
  });

  // One condition decides both the dock and the room kept under it.
  function showsDockCondition() {
    const at = src.indexOf("const showsDock =");
    expect(at).toBeGreaterThan(-1);
    return src.slice(at, src.indexOf(";", at));
  }

  it("hides <CopilotDock /> specifically on /workspace", () => {
    expect(src).toContain("{showsDock && <CopilotDock />}");
    expect(showsDockCondition()).toContain('"/workspace"');
  });
});

describe("app-shell nav: Copilot entry", () => {
  const src = readFileSync(join(process.cwd(), "src/components/app-shell.tsx"), "utf-8");
  it("adds the Copilot entry and hides the dock on /oscar", () => {
    expect(src).toContain('to: "/oscar"');
    const at = src.indexOf("const showsDock =");
    const condition = src.slice(at, src.indexOf(";", at));
    expect(condition).toContain('"/workspace"');
    expect(condition).toContain('"/oscar"');
    expect(condition).toContain('can("copilot:use")');
    expect(src).toContain("{showsDock && <CopilotDock />}");
  });
});

describe("app-shell: top-bar page titles", () => {
  const t = (en: string, de: string) => `${en}|${de}`;

  it("names the Connections page in the top bar", async () => {
    const { corePageTitle } = await import("@/components/app-shell");
    expect(corePageTitle("/connections", t)).toBe("Connections|Verbindungen");
    expect(corePageTitle("/connections?tab=members", t)).toBe("Connections|Verbindungen");
  });

  it("names the company overview and the page of a thing in it", async () => {
    const { corePageTitle } = await import("@/components/app-shell");
    expect(corePageTitle("/overview", t)).toBe("Company overview|Firmenübersicht");
    expect(corePageTitle("/overview/r1", t)).toBe("Company overview|Firmenübersicht");
  });

  it("names who's who", async () => {
    const { corePageTitle } = await import("@/components/app-shell");
    expect(corePageTitle("/directory", t)).toBe("Who's who|Wer ist wer");
  });

  it("names the approvals page in the top bar", async () => {
    const { corePageTitle } = await import("@/components/app-shell");
    expect(corePageTitle("/approvals", t)).toBe("Approvals|Freigaben");
  });

  it("still names the other core pages and leaves unknown paths to the edition", async () => {
    const { corePageTitle } = await import("@/components/app-shell");
    expect(corePageTitle("/members", t)).toBe("Users|Benutzer");
    expect(corePageTitle("/settings", t)).toBe("Settings|Einstellungen");
    expect(corePageTitle("/somewhere-else", t)).toBeUndefined();
  });
});

describe("app-shell nav: flows for every seat", () => {
  const src = readFileSync(join(process.cwd(), "src/components/app-shell.tsx"), "utf-8");

  // Every seat sees the flows its department owns (flow-department
  // permissions), with no `flow:view`: the link must not hide behind it.
  it("shows /flows to a seated member, like /agents and /departments", () => {
    const at = src.indexOf("const SEAT_VISIBLE_NAV =");
    expect(at).toBeGreaterThan(-1);
    const line = src.slice(at, src.indexOf(";", at));
    expect(line).toContain('"/flows"');
  });
});
