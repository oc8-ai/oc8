// The harness's own notes about how a run ended ("[Note: this run ended with
// 2 todo item(s) still open after 3 continuation attempt(s): …]", "[Note: 1
// change(s) were not re-verified: …]") are appended to a run's output for the
// run record and the agents that read it (backend agent/harness, see
// `strip_internal_notes` in harness/pipeline.py, which keeps them out of the
// saved chat answer). They are never part of the answer a person reads: an
// answer saved before that, or a timeline run's raw output, drops them here.

const NOTE = /\s*\[Note: (?:this run ended with |\d+ change\(s\) were not re-verified)[\s\S]*$/;

/** The answer without the harness's trailing notes. */
export function withoutInternalNotes(text: string): string {
  const at = text.search(NOTE);
  return at === -1 ? text : text.slice(0, at);
}
