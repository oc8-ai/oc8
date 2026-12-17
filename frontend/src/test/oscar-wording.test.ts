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

// A lone lowercase "copilot" is mostly an identifier (query key, route id,
// union member, tab id). It is visible copy only where text is shown: JSX text,
// a `{...}` child, a t("...") argument, a branch of a `de ? ... : ...`, or the
// value of a text attribute.
const TEXT_ATTRIBUTES = new Set(["aria-label", "title", "placeholder", "alt", "label"]);
function shownAsText(node: ts.Node): boolean {
  const parent = node.parent;
  if (ts.isJsxText(node) || ts.isJsxExpression(parent)) return true;
  if (ts.isConditionalExpression(parent) && parent.condition !== node) return true;
  if (ts.isCallExpression(parent) && ts.isIdentifier(parent.expression)) {
    return parent.expression.text === "t";
  }
  return (
    ts.isJsxAttribute(parent) &&
    ts.isIdentifier(parent.name) &&
    TEXT_ATTRIBUTES.has(parent.name.text)
  );
}

function violations(file: string, text?: string): string[] {
  const rel = relative(SRC, file);
  const source = text ?? readFileSync(file, "utf8");
  const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const found: string[] = [];
  const check = (node: ts.Node, text: string) => {
    const loneCopilot = text.trim().toLowerCase() === "copilot" && shownAsText(node);
    if (!offending(text) && !loneCopilot) return;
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
    for (const ok of ["copilot:use", "/settings/copilot", "copilot-dock-panel", "oc8-copilot-x"]) {
      expect(offending(ok), ok).toBe(false);
    }
  });

  it("catches a lone lowercase copilot shown as text, not as an identifier", () => {
    const f = join(SRC, "x.tsx");
    expect(violations(f, 'const a = t("copilot", "copilot");')).toHaveLength(2);
    expect(violations(f, "const a = <b>copilot</b>;")).toHaveLength(1);
    expect(violations(f, 'const k = ["copilot", "profile"]; const m = x === "copilot";')).toEqual(
      [],
    );
  });

  it("no visible text in src/ says Copilot", { timeout: 60_000 }, () => {
    const all = sourceFiles(SRC).flatMap((f) => violations(f));
    expect(all).toEqual([]);
  });
});
