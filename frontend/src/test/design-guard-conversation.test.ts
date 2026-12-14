// frontend/src/test/design-guard-conversation.test.ts
// Spec invariant 13: no new arbitrary text sizes, raw colours or spinners for
// content loading in the chat. A source scan, like
// steps-never-in-the-message-stream.test.ts, because the defect is a NEW line
// in a NEW file that no render test would look at.
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const ROOT = join(process.cwd(), "src", "components", "conversation");
const STYLES = join(process.cwd(), "src", "styles.css");

function files(dir: string, acc: string[] = []): string[] {
  if (!existsSync(dir)) return acc;
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) files(full, acc);
    else if (/\.tsx?$/.test(entry) && !/\.test\.tsx?$/.test(entry)) acc.push(full);
  }
  return acc;
}

const RULES: Array<[string, RegExp]> = [
  ["arbitrary text size", /text-\[\d+(px|rem|em)\]/],
  [
    "raw palette colour",
    /\b(?:bg|text|border|ring|from|to|via)-(?:amber|emerald|blue|red|green|yellow|orange|sky|slate|gray|zinc)-\d{2,3}\b/,
  ],
  ["hard-coded light/dark", /\b(?:bg-white|text-black|bg-black|text-white)\b/],
  ["hex colour in a component", /#[0-9a-fA-F]{6}\b/],
  ["spinner for loading", /animate-spin/],
  ["bare rounded", /(?<![\w-])rounded(?![\w-])/],
  ["arbitrary padding", /\bp[xytrbl]?-\[\d/],
];

describe("DESIGN.md guard for components/conversation", () => {
  it("has no forbidden classes", () => {
    const offenders: string[] = [];
    for (const path of files(ROOT)) {
      const source = readFileSync(path, "utf8");
      for (const [name, rule] of RULES) {
        if (rule.test(source)) offenders.push(`${path.slice(ROOT.length + 1)}: ${name}`);
      }
    }
    expect(offenders).toEqual([]);
  });

  it("declares the chat utilities and one global reduced-motion rule", () => {
    const css = readFileSync(STYLES, "utf8");
    for (const utility of [
      "text-micro",
      "turn-in",
      "text-shimmer",
      "stream-tail",
      "presence-mark",
    ]) {
      expect(css).toContain(`@utility ${utility}`);
    }
    expect(css).toMatch(/@media \(prefers-reduced-motion: reduce\)\s*\{\s*\*,/);
  });

  it("guards every spring keyframe with its own reduced-motion rule", () => {
    const css = readFileSync(STYLES, "utf8");
    // keyframe -> the utility that runs it; the utility needs its own guard.
    const pairs: Array<[string, string]> = [
      ["oc8-own-rise", "own-rise"],
      ["oc8-octopus-breathe", "octopus-breathe"],
      ["oc8-badge-pop", "badge-pop"],
      ["oc8-tab-spring", "tab-spring"],
      ["oc8-decision-leave", "decision-leave"],
      ["oc8-decision-pop", "decision-pop"],
      ["oc8-decision-draw", "decision-draw"],
      ["oc8-fresh-in", "stream-tail"],
    ];
    for (const [keyframes, utility] of pairs) {
      expect(css).toContain(`@keyframes ${keyframes}`);
      const start = css.indexOf(`@utility ${utility}`);
      expect(start).toBeGreaterThan(-1);
      const block = css.slice(
        start,
        css.indexOf("\n}\n", css.indexOf(`animation: ${keyframes}`, start)),
      );
      expect(block).toContain(`animation: ${keyframes}`);
      expect(block).toMatch(/prefers-reduced-motion: reduce/);
    }
  });

  it("reads the chat at the approved fluid scale, headings in Inter", () => {
    const css = readFileSync(STYLES, "utf8");
    for (const utility of ["text-chat", "chat-prose"]) {
      const start = css.indexOf(`@utility ${utility} {`);
      expect(start, utility).toBeGreaterThan(-1);
      const block = css.slice(start, css.indexOf("\n}\n", start));
      expect(block).toContain("font-size: clamp(14.5px, 0.35vw + 13px, 16px)");
      expect(block).toContain("line-height: 1.7");
    }
    const prose = css.slice(css.indexOf("@utility chat-prose {"));
    expect(prose.slice(0, prose.indexOf("\n}\n"))).toMatch(
      /:is\(h1, h2, h3, h4\) \{\s*font-family: var\(--font-sans\)/,
    );
  });

  it("keeps the member-approved blue-tinted theme tokens (spec §6)", () => {
    const css = readFileSync(STYLES, "utf8");
    const block = (selector: string) => {
      const start = css.indexOf(`\n${selector} {`);
      return css.slice(start, css.indexOf("\n}\n", start));
    };
    const token = (b: string, name: string) =>
      new RegExp(`--${name}:\\s*([^;]+);`).exec(b)?.[1].trim();
    const expected: Record<string, Record<string, string>> = {
      ":root": {
        background: "#f5f7fb",
        card: "#ffffff",
        muted: "#edf1f8",
        border: "rgba(20, 40, 90, 0.1)",
        foreground: "#1c2230",
        "muted-foreground": "#5b6475",
        primary: "#286bff",
      },
      ".dark": {
        background: "#1b1f27",
        card: "#252a34",
        muted: "#2e3440",
        border: "rgba(160, 180, 255, 0.1)",
        foreground: "#ebedf2",
        "muted-foreground": "#a2a9b8",
        primary: "#286bff",
      },
    };
    for (const [selector, tokens] of Object.entries(expected)) {
      const b = block(selector);
      for (const [name, value] of Object.entries(tokens)) {
        expect(token(b, name), `${selector} --${name}`).toBe(value);
      }
    }
  });

  it("defines the spring tokens with a bezier fallback", () => {
    const css = readFileSync(STYLES, "utf8");
    expect(css).toMatch(/--ease-spring:\s*linear\(/);
    expect(css).toMatch(/--ease-spring-soft:\s*linear\(/);
    expect(css).toMatch(/@supports not \(animation-timing-function: linear\(0, 1\)\)/);
  });
});
