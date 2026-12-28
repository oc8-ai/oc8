// What the company overview shows, as it stands in the address: coming back
// from a thing leads to the same list.

import { isUuid } from "@/lib/ids";

/** Fewer characters than this are not searched for. */
export const SHORTEST_WORD = 2;
/** In these scripts one character can be a whole name. */
const WHOLE_WORD = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
/** How long typing has to stop before the word is searched for. */
export const TYPING_MS = 350;
/** What the server takes. */
export const LONGEST_WORD = 200;

export interface OverviewSearch {
  q?: string;
  /** Without one: every kind for a word, else the first of the list. */
  kind?: string;
  open?: true;
  /** Without one: the company, where there is something of it to see. */
  tab?: OverviewTab;
  /** One of the person's own watches, whose news are shown: a notice leads here. */
  watch?: string;
}

export const OVERVIEW_TABS = ["company", "mine"] as const;
export type OverviewTab = (typeof OVERVIEW_TABS)[number];

/** The word to search for in what was typed; undefined while it is too short. */
export function wordOf(typed: string): string | undefined {
  const word = typed.replaceAll("\0", "").trim().slice(0, LONGEST_WORD);
  return word.length >= SHORTEST_WORD || WHOLE_WORD.test(word) ? word : undefined;
}

export function overviewSearch(search: Record<string, unknown>): OverviewSearch {
  const { q, kind, open, watch } = search;
  const tab = OVERVIEW_TABS.find((one) => one === search.tab);
  // The router reads a word of digits in the address as a number.
  const word = typeof q === "string" || typeof q === "number" ? wordOf(String(q)) : undefined;
  return {
    ...(word ? { q: word } : {}),
    ...(typeof kind === "string" && kind ? { kind } : {}),
    ...(open === true ? { open } : {}),
    ...(tab ? { tab } : {}),
    ...(isUuid(watch) ? { watch } : {}),
  };
}
