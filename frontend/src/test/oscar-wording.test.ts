// The Copilot is called Oscar. No visible text may say "Copilot" any more: not
// "Copilot", not "Copilots", not lowercase "copilot" in prose, not the German
// "Copiloten", and not the old "oc8 Assistant". Identifiers stay as they are
// (test ids, storage keys, `copilot:*` permission keys, API paths, query keys),
// and they never contain whitespace, so the scan is:
//   - a string literal or JSX text that contains whitespace is prose: it must
//     not mention the word (any case);
//   - a literal without whitespace is a single word or an identifier: it must
//     not start with a capital "Copilot", which is how visible copy writes it.
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = join(__dirname, "..");

const WORD = /copilot(s|en)?/i;
const OLD_NAME = /oc8 Assistant/i;

// Every entry names a file and the exact literal that may keep the word.
const ALLOWED: { file: string; text: string; why: string }[] = [
  // (none yet)
];

function sourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) {
      if (name === "test") continue; // tests are not shipped copy
      out.push(...sourceFiles(full));
    } else if (/\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name) && name !== "routeTree.gen.ts") {
      out.push(full);
    }
  }
  return out;
}

function offending(text: string): boolean {
  if (OLD_NAME.test(text)) return true;
  if (!WORD.test(text)) return false;
  if (/\s/.test(text.trim())) return true; // prose, any case
  return /Copilot(s|en)?/.test(text); // a visible single word is capitalised
}

function violations(file: string): string[] {
  const rel = relative(SRC, file);
  const source = readFileSync(file, "utf8");
  const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const found: string[] = [];
  const check = (node: ts.Node, text: string) => {
    if (!offending(text)) return;
    if (ALLOWED.some((a) => a.file === rel && a.text === text)) return;
    const { line } = sf.getLineAndCharacterOfPosition(node.getStart(sf));
    found.push(`${rel}:${line + 1}: ${text.trim().slice(0, 90)}`);
  };
  const visit = (node: ts.Node) => {
    if (
      ts.isStringLiteral(node) ||
      ts.isNoSubstitutionTemplateLiteral(node) ||
      ts.isTemplateHead(node) ||
      ts.isTemplateMiddle(node) ||
      ts.isTemplateTail(node) ||
      ts.isJsxText(node)
    ) {
      check(node, node.text);
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return found;
}

describe("oscar wording", () => {
  it("catches the spellings it is meant to catch", () => {
    for (const bad of [
      "Copilot",
      "Copilots",
      "Mit dem Copilot besprechen",
      "ask the copilot",
      "Vom Copiloten",
      "Des Copilots",
      "oc8 Assistant",
      "Copilot-Entwurf",
    ]) {
      expect(offending(bad), bad).toBe(true);
    }
    for (const ok of [
      "copilot:use",
      "/settings/copilot",
      "copilot-dock-panel",
      "oc8-copilot-x",
      "copilot",
    ]) {
      expect(offending(ok), ok).toBe(false);
    }
  });

  it("no visible text in src/ says Copilot", { timeout: 60_000 }, () => {
    const all = sourceFiles(SRC).flatMap(violations);
    expect(all).toEqual([]);
  });
});
