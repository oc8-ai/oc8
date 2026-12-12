// The harness's note on how a run ended never shows in a chat answer
// (agent-control spec §6); the backend's strip_internal_notes does the same
// for answers it saves, this covers older answers and raw timeline output.
import { describe, expect, it } from "vitest";

import { withoutInternalNotes } from "@/components/conversation/internal-notes";

const TODO_NOTE =
  "[Note: this run ended with 1 todo item(s) still open after 3 continuation attempt(s):\n" +
  "- [pending] BLOCKIERT: Auswertung des Dry-Run-Berichts (Run 01a2659a)]";

describe("withoutInternalNotes", () => {
  it("drops a trailing todo, procedure or verify note and all after it", () => {
    const answer = "**Entscheidungen angefordert:** keine.";
    expect(withoutInternalNotes(`${answer}\n\n${TODO_NOTE}`)).toBe(answer);
    expect(
      withoutInternalNotes(
        `${answer}\n\n${TODO_NOTE}\n\n[Note: 2 change(s) were not re-verified: crm.lead 7]`,
      ),
    ).toBe(answer);
    expect(
      withoutInternalNotes(
        `${answer}\n\n[Note: this run ended with required procedure steps still open after 3 continuation attempt(s):\n- A / s1: x]`,
      ),
    ).toBe(answer);
  });

  it("keeps a note quoted in the middle of an answer", () => {
    const quoted =
      'Im Lauf stand "[Note: this run ended with 2 todo item(s) still open" – ' +
      "das heißt, zwei Punkte waren offen.\n\nDanach habe ich beide erledigt.";
    expect(withoutInternalNotes(quoted)).toBe(quoted);
    const whole = `Vorher:\n\n${TODO_NOTE}\n\nUnd jetzt ist alles erledigt.`;
    expect(withoutInternalNotes(whole)).toBe(whole);
    expect(withoutInternalNotes(`${quoted}\n\n${TODO_NOTE}`)).toBe(quoted);
    expect(withoutInternalNotes(`${whole}\n\n${TODO_NOTE}`)).toBe(whole);
  });

  it("leaves an answer without a harness note alone", () => {
    for (const text of ["", "Plain.", "[Note: bring the contract] — your words"]) {
      expect(withoutInternalNotes(text)).toBe(text);
    }
  });
});
