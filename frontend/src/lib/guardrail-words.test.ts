import { describe, expect, it } from "vitest";
import {
  BROWSER_WORDS,
  MATCH_PROBLEM_WORDS,
  reasonWords,
  REASON_WORDS,
  TEST_FAILURE_WORDS,
} from "@/lib/guardrail-words";
// The server's words, exported from `copilot/guardrail_words.py` (a backend
// test pins that this copy matches the module).
import SERVER from "@/lib/guardrail-words.json";

const de = (_en: string, german: string) => german;
const en = (english: string) => english;

describe("guardrail words", () => {
  it.each([
    ["reason", REASON_WORDS],
    ["match_problem", MATCH_PROBLEM_WORDS],
    ["test_failure", TEST_FAILURE_WORDS],
  ] as const)("%s says what the server says, in German and English", (name, words) => {
    const server = SERVER[name] as Record<string, { de: string; en: string }>;
    expect(Object.keys(server).length).toBeGreaterThan(5);
    expect(Object.keys(words).sort()).toEqual(Object.keys(server).sort());
    for (const [code, said] of Object.entries(server)) {
      expect(words[code](de)).toBe(said.de);
      expect(words[code](en)).toBe(said.en);
    }
  });

  it("covers every code the rule editor can show", () => {
    for (const code of ["entity_from_call", "incomplete", "personal_login"]) {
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
      "invalid_entity",
      "too_many_reads",
      "entity_required",
      "no_record_lookup",
      "record_unusable",
      "personal_login",
    ]) {
      expect(BROWSER_WORDS[code]).toBeDefined();
    }
  });

  it("adds a test's failure and an own action's problem, as reason_words does", () => {
    expect(reasonWords({ reason: "test_failed", failure: "entity_from_call" }, de)).toBe(
      "Der Test an einem echten Datensatz hat nicht geklappt: welche Datensatz-Art gelesen wird, steht erst im Aufruf: gib beim erneuten Testen eine an, z. B. account.move",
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
