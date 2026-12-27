// Which `[3]` in an answer cites a source, and which is the text's own. The
// server decides by the same rule what an answer lists as its sources
// (`oc8/records/citations.py`, which says why); both read the same cases.

const MARK = /\[(\d{1,2})\]/g;
// Blocks between fences, also one still streaming, inline code, formulas
// (after `mathInProse`, all math is `$$`) and HTML's code.
const CODE =
  /(`{3,}|~{3,})[\s\S]*?(?:\1|$)|(`{1,2})(?!`)(?:(?!\n[ \t]*\n)[^`]|(?!\2(?!`))`)+\2(?!`)|\$\$[\s\S]*?(?:\$\$|$)|<(pre|code)\b[\s\S]*?(?:<\/\3>|$)/gi;
const LIST_ITEM = /^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]/;
const INDENTED = /^(?: {4}| {0,3}\t)/;
const DEFINED =
  /(?:^|<(?:p|li|div|td|br|dt)\b[^<>\n]{0,200}>)(?:[ \t>*+|•_-]|\d{1,3}[.)][ \t]|<[^<>\n]{0,200}>)*\[(\d{1,2})\](?=[*_]{0,2}(?::|[ \t]+(?!\[\d{1,2}\])[^\s.,;:!?)]|(?:[ \t]*\[\d{1,2}\])+[ \t]+[\p{L}\p{N}_]|[ \t]*\n[ \t>]*<?https?:\/\/))/gimu;
const JOINED =
  /(?:[\p{L}\p{N}_)\]}[{=<>/\\@#$%&~^+-]|[^\s(]\(|[,;]|[=<>[{]\s+|['"]\s*[,:]\s*|(?:^|\n)[ \t]*(?:-[ \t]+)?[a-z_][\p{L}\p{N}_.-]*:[ \t]*|(?:^|[^\p{L}\p{N}_])(?:[\p{L}\p{N}_]+_[\p{L}\p{N}_]*|ids?)\s+(?:not\s+)?in\s+)$/u;
const GOES_ON = /^(?:[\p{L}\p{N}_([{]|\.[\p{L}\p{N}_]|\s*[\]}])/u;
const BEHIND_ANOTHER = /(\[\d{1,2}\])[,;]?$/;
const BACK = 80;

function indentedCode(text: string): [number, number][] {
  const found: [number, number][] = [];
  let at = 0;
  let inList = false;
  for (const line of text.split("\n")) {
    const end = at + line.length + 1;
    if (line.trim()) {
      const indented = INDENTED.test(line);
      if (LIST_ITEM.test(line) && (inList || !indented)) inList = true;
      else if (!indented) inList = inList && /^[ \t]/.test(line);
      else if (!inList) found.push([at, end]);
    }
    at = end;
  }
  return found;
}

/** Where the marks that cite are in `text`, and their numbers. */
export function citations(text: string): { at: number; n: number }[] {
  const marks = [...text.matchAll(MARK)];
  if (marks.length === 0) return [];
  const defined = new Set([...text.matchAll(DEFINED)].map((m) => Number(m[1])));
  const code = [
    ...[...text.matchAll(CODE)].map((m): [number, number] => [m.index, m.index + m[0].length]),
    ...indentedCode(text),
  ];
  const found: { at: number; n: number }[] = [];
  let lastEnd = -1;
  for (const mark of marks) {
    const at = mark.index;
    const n = Number(mark[1]);
    if (defined.has(n) || code.some(([a, b]) => a <= at && at < b)) continue;
    const before = text.slice(Math.max(0, at - BACK), at);
    const behind = BEHIND_ANOTHER.exec(before);
    const apart = behind
      ? lastEnd === at - before.length + behind.index + behind[1].length
      : !JOINED.test(before);
    const end = at + mark[0].length;
    const after = text.slice(end, end + BACK);
    if (!apart || (!/^\[\d{1,2}\]/.test(after) && GOES_ON.test(after))) continue;
    found.push({ at, n });
    lastEnd = end;
  }
  return found;
}
