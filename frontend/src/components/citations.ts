// Which `[3]` in an answer cites a source, and which is the text's own. The
// server decides by the same rule what an answer lists as its sources
// (`oc8/records/citations.py`, which says why); both read the same cases.

const MARK = /\[([0-9]{1,2})\](?!\()/g;
// Blocks between fences and `<pre>`, also one still streaming, inline code,
// formulas (see `mathInProse`) and what a backslash takes its meaning from.
const CODE =
  /(`{3,}|~{3,})[\s\S]*?(?:\1|$)|(?<!`)(`{1,2})(?!`)(?:(?!\n[ \t]*\n)[\s\S])*?[^`]\2(?!`)|<pre>[\s\S]*?(?:<\/pre>[^\n]*|$)|<code>[\s\S]*?(?:<\/code>|$)|\$\$[\s\S]*?(?:\$\$|$)|\$(?![\s$])(?:(?!\n[ \t]*\n)[^$])*(?<![\s\\])\$(?![\p{L}\p{N}$])|\\\((?:(?!\n[ \t]*\n)[\s\S]){0,500}?\\\)|\\\[(?:(?!\n[ \t]*\n)[\s\S]){0,500}?\\\]|\\[\\$[(]/gu;
const DEFINED =
  /^[ \t>*+_-]*\[([0-9]{1,2})\][*_]*:?[*_]*(?:\s*<?https?:\/\/|[^\n]*https?:\/\/[^\s]{1,500}[ \t]*$)/gm;
const LIST_ITEM = /^[ \t]*(?:[-*+]|[0-9]{1,9}[.)])[ \t]/;
const INDENTED = /^(?: {4}| {0,3}\t)/;

function indentedCode(text: string): [number, number][] {
  const found: [number, number][] = [];
  let at = 0;
  let inList = false;
  let inText = false;
  for (const line of text.split("\n")) {
    const end = at + line.length + 1;
    const indented = INDENTED.test(line);
    if (!line.trim()) inText = false;
    else if (LIST_ITEM.test(line) && (inList || !indented)) inList = inText = true;
    else if (!indented) {
      inList = inList && /^[ \t]/.test(line);
      inText = true;
    } else if (!inList && !inText) found.push([at, end]);
    at = end;
  }
  return found;
}

/** Where `text` has code, inline or fenced: nothing in there is a link. */
export function codeIn(text: string): [number, number][] {
  return [...text.matchAll(CODE)]
    .filter((m) => /^[`~<]/.test(m[0]))
    .map((m) => [m.index, m.index + m[0].length]);
}

/** Where the marks that cite are in `text`, and their numbers. */
export function citations(text: string): { at: number; n: number }[] {
  const marks = [...text.matchAll(MARK)];
  if (marks.length === 0) return [];
  const defined = new Set([...text.matchAll(DEFINED)].map((m) => m[1]));
  const code = [
    ...[...text.matchAll(CODE)].map((m): [number, number] => [m.index, m.index + m[0].length]),
    ...indentedCode(text),
  ];
  return marks
    .filter((m) => !defined.has(m[1]) && !code.some(([a, b]) => a <= m.index && m.index < b))
    .map((m) => ({ at: m.index, n: Number(m[1]) }));
}
