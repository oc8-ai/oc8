// iOS Safari zooms into a focused field whose font-size is below 16px. Every
// raw field a phone user types into carries `text-base md:text-sm` (the
// ui/input convention): 16px on phones, unchanged on desktop -- or, the chat
// composer, the chat's reading size `text-chat`. Reading the
// source keeps this cheap; these components are heavy to render.
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const FIELDS: Array<[file: string, tag: string]> = [
  ["components/conversation/composer.tsx", 'aria-label={t("Message", "Nachricht")}'],
  ["components/conversation/copilot-sidebar.tsx", 'aria-label={t("Chat name", "Chat-Name")}'],
  ["components/conversation/context-search.tsx", 'aria-label={t("Search", "Suchen")}'],
  ["components/conversation/data-source-browser.tsx", 'aria-label={t("Search sources"'],
  ["components/conversation/run-steering.tsx", 'aria-label={t("Edit queued message"'],
  ["components/conversation/question-card.tsx", "aria-label={label}"],
  ["components/conversation/user-turn.tsx", 'aria-label={t("Edit message"'],
  ["components/ui/command.tsx", "<CommandPrimitive.Input"],
];

describe("fields stay at 16px on phones", () => {
  it.each(FIELDS)("%s", (file, marker) => {
    const source = readFileSync(`${process.cwd()}/src/${file}`, "utf8");
    const start = source.indexOf(marker);
    expect(start, `${marker} not found`).toBeGreaterThan(-1);
    // The field's own className sits within its opening tag.
    const className = source.slice(start).match(/className=(?:\{cn\(\s*)?"([^"]*)"/);
    expect(className, "no className after the field").not.toBeNull();
    const classes = className![1].split(/\s+/);
    expect(classes).not.toContain("text-sm");
    // The chat composer types at the chat's reading size (`text-chat`, never
    // under 14.5px; the global phone rule below lifts it to 16px there).
    if (classes.includes("text-chat")) return;
    expect(classes).toContain("text-base");
    expect(classes).toContain("md:text-sm");
  });
});

describe("global phone rule", () => {
  const css = readFileSync(`${process.cwd()}/src/styles.css`, "utf8");

  it("lifts text-entry fields to 16px on phones, outside any layer", () => {
    const start = css.indexOf("@media (max-width: 767.98px) {\n  input:not(");
    expect(start).toBeGreaterThan(-1);
    // Unlayered: the media block sits at the top level, after the last @layer block closes.
    expect(
      css
        .slice(0, start)
        .split("\n")
        .filter((l) => l === "}").length,
    ).toBeGreaterThan(0);
    const block = css.slice(start, css.indexOf("\n}\n", start));
    for (const type of [
      "checkbox",
      "radio",
      "range",
      "color",
      "file",
      "button",
      "submit",
      "reset",
      "image",
      "hidden",
    ]) {
      expect(block).toContain(`[type="${type}"]`);
    }
    for (const sel of ["textarea", "select", '[contenteditable="true"]']) {
      expect(block).toContain(sel);
    }
    expect(block).toContain("font-size: max(16px, 1em)");
  });
});
