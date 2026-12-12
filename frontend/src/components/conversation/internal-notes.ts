// The harness's own notes about how a run ended ("[Note: this run ended with
// 2 todo item(s) still open after 3 continuation attempt(s): …]", "[Note: 1
// change(s) were not re-verified: …]") are appended to a run's output for the
// run record and the agents that read it (backend agent/harness, see
// `strip_internal_notes` in harness/internal_notes.py, which keeps them out of
// the saved chat answer). They are never part of the answer a person reads: an
// answer saved before that, or a timeline run's raw output, drops them here.
//
// Only the notes that END the text go, matched by their exact shape (item
// text may hold brackets of its own): a note quoted mid-answer, or text that
// only starts like one, is the answer's and stays.

const ITEMS = String.raw`(?:\n- [^\n]*)*\]`;
const ONE_NOTE =
  String.raw`\[Note: (?:` +
  String.raw`this run ended with \d+ todo item\(s\) still open after ` +
  String.raw`\d+ continuation attempt\(s\):` +
  ITEMS +
  String.raw`|this run ended with required procedure steps still open after ` +
  String.raw`\d+ continuation attempt\(s\):` +
  ITEMS +
  String.raw`|\d+ change\(s\) were not re-verified: [^\n]*\]` +
  ")";
const TRAILING_NOTES = new RegExp(String.raw`(?:(?:^|\s+)` + ONE_NOTE + String.raw`)+\s*$`);

/** The answer without the harness's trailing notes. */
export function withoutInternalNotes(text: string): string {
  const at = text.search(TRAILING_NOTES);
  return at === -1 ? text : text.slice(0, at);
}
