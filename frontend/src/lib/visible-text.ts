// Text from outside -- a model, a mail, a record -- on a card somebody decides
// by what they read there: nothing in it may hide, or turn the reading
// direction. The same rule as on the phone (backend `channels/shown.py`,
// `visible`): what is drawn as nothing stands there as `[U+202E]`.

const MARKS = { ZWNJ: "\u200c", ZWJ: "\u200d", ZWSP: "\u200b", RLM: "\u200f", ALM: "\u061c" };
const VARIATION = ["\ufe0e", "\ufe0f"];

/** Drawn as nothing though Unicode counts them as letters, marks or signs. */
const BLANK = new Set(
  "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0\u2065",
);
const CONTROL =
  /[\p{Cc}\p{Cf}\p{Co}\p{Cs}\p{Zl}\p{Zp}\ufe00-\ufe0f\ufff0-\ufff8]|[\u{e0000}-\u{e0fff}]/u;
/** Scripts that write with joiners. */
const JOINING = /[\u0600-\u0dff\u1000-\u109f\u1780-\u18af\ufb50-\ufdff\ufe70-\ufefc]/;
/** Scripts that mark the end of a word, as nobody writes a space there. */
const WITHOUT_SPACES = /[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff]/;
const EMOJI = /\p{Extended_Pictographic}|\p{Emoji_Modifier}/u;
const CHINESE = /\p{Script=Han}/u;
/** Drawn as a picture of its own: not the signs of Latin-1. */
const isPicture = (char: string) => char >= "\u2190" && EMOJI.test(char);
/** The flags of England, Scotland and Wales end in letters nobody sees. */
const FLAG =
  /^\u{1f3f4}\u{e0067}\u{e0062}(?:\u{e0065}\u{e006e}\u{e0067}|\u{e0073}\u{e0063}\u{e0074}|\u{e0077}\u{e006c}\u{e0073})\u{e007f}/u;
const LETTER = /\p{L}/u;
const RIGHT_TO_LEFT = /[\u0590-\u05ff\u07c0-\u085f\ufb1d-\ufb4f]/;
const ARABIC = /[\u0600-\u07bf\u0860-\u08ff\ufb50-\ufdff\ufe70-\ufefc]/;

const isInvisible = (char: string) => BLANK.has(char) || CONTROL.test(char);
const isLetterOf = (char: string, script: RegExp) =>
  LETTER.test(char) && script.test(char) && !isInvisible(char);

/** Whether an invisible character does here what it is made for. */
function belongs(char: string, before: string, after: string): boolean {
  switch (char) {
    case MARKS.ZWJ:
      if (isPicture(after)) return isPicture(before) || before === VARIATION[1];
      return JOINING.test(before);
    case MARKS.ZWNJ:
      return JOINING.test(before);
    case MARKS.RLM:
      return (
        isLetterOf(before, RIGHT_TO_LEFT) ||
        isLetterOf(after, RIGHT_TO_LEFT) ||
        isLetterOf(after, ARABIC)
      );
    case MARKS.ALM:
      return isLetterOf(before, ARABIC) || isLetterOf(after, ARABIC);
    case MARKS.ZWSP:
      return [before, after].every((side) => WITHOUT_SPACES.test(side) && !isInvisible(side));
  }
  if (VARIATION.includes(char))
    return EMOJI.test(before) || (/^[0-9#*]$/.test(before) && after === "\u20e3");
  // Which of the forms of a Chinese character is meant.
  return /[\ufe00-\ufe0f\u{e0100}-\u{e01ef}]/u.test(char) && CHINESE.test(before);
}

function withCodes(text: string): string {
  const signs = Array.from(text.replace(/\r\n?/g, "\n"));
  const out: string[] = [];
  for (let at = 0; at < signs.length; at++) {
    const char = signs[at];
    const flag = char === "\u{1f3f4}" ? FLAG.exec(signs.slice(at, at + 7).join("")) : null;
    if (flag) {
      out.push(flag[0]);
      at += Array.from(flag[0]).length - 1;
    } else if (
      char === "\n" ||
      char === "\t" ||
      !isInvisible(char) ||
      belongs(char, out[out.length - 1] ?? "", signs[at + 1] ?? "")
    ) {
      out.push(char);
    } else {
      const code = char.codePointAt(0) ?? 0;
      out.push(`[U+${code.toString(16).toUpperCase().padStart(4, "0")}]`);
    }
  }
  return out.join("");
}

/** `text` with everything in it to be seen. Tabs and line breaks stay; a long
 *  run of nothing, which would push the rest out of sight, says how long it is. */
export function visibleText(text: string): string {
  return withCodes(text)
    .replace(/\n(?:[^\S\n]*\n){3,}/g, (run) => `\n[${run.split("\n").length - 1} line breaks]\n`)
    .replace(/[^\S\n]{21,}/g, (run) => `[${run.length} spaces]`);
}

/** The same for a title or a name, on one line. */
export function oneVisibleLine(text: string): string {
  return withCodes(text).split(/\s+/).filter(Boolean).join(" ");
}
