import { readFileSync } from "fs";
import { resolve } from "path";
import { describe, expect, it } from "vitest";
import {
  BROWSER_WORDS,
  MATCH_PROBLEM_WORDS,
  reasonWords,
  REASON_WORDS,
  TEST_FAILURE_WORDS,
} from "@/lib/guardrail-words";

const SERVER = readFileSync(
  resolve(__dirname, "../../../backend/src/oc8/copilot/guardrail_words.py"),
  "utf8",
);

/** The keys and German words of one of the server's maps. Adjacent string
 *  literals are joined, as Python joins them. */
function serverMap(name: string): Map<string, string> {
  const start = SERVER.indexOf(`${name}: Final`);
  const body = SERVER.slice(start, SERVER.indexOf("\n}\n", start));
  const out = new Map<string, string>();
  const entry = /"(\w+)": \(\s*((?:"(?:[^"\\]|\\.)*"\s*)+),/g;
  for (const m of body.matchAll(entry)) {
    const de = [...m[2].matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((x) => x[1]).join("");
    out.set(m[1], de);
  }
  return out;
}

const de = (en: string, german: string) => german;
const en = (english: string) => english;

describe("guardrail words", () => {
  it.each([
    ["REASON_WORDS", REASON_WORDS],
    ["MATCH_PROBLEM_WORDS", MATCH_PROBLEM_WORDS],
    ["TEST_FAILURE_WORDS", TEST_FAILURE_WORDS],
  ] as const)("%s says what the server says", (name, words) => {
    const server = serverMap(name);
    expect(server.size).toBeGreaterThan(5);
    expect(Object.keys(words).sort()).toEqual([...server.keys()].sort());
    for (const [code, german] of server) expect(words[code](de)).toBe(german);
  });

  it("covers every code the rule editor can show", () => {
    for (const code of ["entity_from_call", "incomplete"]) {
      expect(TEST_FAILURE_WORDS[code]).toBeDefined();
    }
    for (const code of [
      "read_tool_not_declared",
      "check_path_not_declared",
      "schema_unknown",
      "catalog_unknown",
      "test_pending",
    ]) {
      expect(REASON_WORDS[code]).toBeDefined();
    }
    for (const code of [
      "invalid_example_id",
      "too_many_reads",
      "entity_required",
      "no_record_lookup",
      "record_unusable",
    ]) {
      expect(BROWSER_WORDS[code]).toBeDefined();
    }
  });

  it("adds a test's failure and an own action's problem, as reason_words does", () => {
    expect(reasonWords({ reason: "test_failed", failure: "entity_from_call" }, de)).toBe(
      "Der Test an einem echten Datensatz hat nicht geklappt: welcher Datensatz gelesen wird, steht erst im Aufruf, also gibt es kein Beispiel",
    );
    expect(
      reasonWords(
        { reason: "match_not_in_schema", problem: "not_declared", path: "values.state" },
        en,
      ),
    ).toBe(
      "The own action can never be recognised like this: The action has no field “values.state”",
    );
    expect(reasonWords({ reason: "something_else" }, de)).toBeNull();
  });
});
