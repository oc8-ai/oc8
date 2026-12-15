// Result fields as a form holds them: what an agent hands back, typed by a
// person. Shared by the batch wizard and a flow's agent stage.

import {
  MAX_CHOICE_OPTIONS,
  MAX_RESULT_COLUMNS,
  type ResultColumn,
  type ResultColumnType,
} from "@/lib/agent-batches";

/** One field as typed. A choice's `options` are the source of truth;
 *  `optionsText` is only the editor's input for them (comma-separated), so a
 *  loaded option holding a comma stays one option until the text is edited.
 *  A list's item fields are drafts themselves (used only when `type` is
 *  list). `extra` keeps a loaded field's keys the form does not model. */
export interface ResultFieldDraft {
  name: string;
  description: string;
  type: ResultColumnType;
  options: string[];
  optionsText: string;
  itemFields: ResultFieldDraft[];
  extra: Record<string, unknown>;
}

export const emptyResultField = (): ResultFieldDraft => ({
  name: "",
  description: "",
  type: "string",
  options: [],
  optionsText: "",
  itemFields: [],
  extra: {},
});

/** The options typed into the editor: comma-separated, blanks dropped. */
export function parseOptions(text: string): string[] {
  return text
    .split(",")
    .map((o) => o.trim())
    .filter(Boolean);
}

const MODELLED = ["name", "description", "type", "options", "item_fields"];

const loose = (v: unknown): string => (typeof v === "string" ? v : "");

/** Fields as the form edits them. Loaded fields come from specs and batches
 *  the server accepts loosely (a field without `description`, say), so a
 *  missing or non-string name or description reads as empty, not as a crash
 *  later on. */
export function toResultFieldDrafts(cols: ResultColumn[]): ResultFieldDraft[] {
  if (cols.length === 0) return [emptyResultField()];
  return cols.map((raw) => {
    // A field that is not an object reads as a blank one (the server rejects it).
    const c = (typeof raw === "object" && raw !== null ? raw : {}) as Partial<ResultColumn>;
    // The server's default for a field without one.
    const type = c.type ?? "string";
    const options = Array.isArray(c.options) ? c.options.filter((o) => typeof o === "string") : [];
    return {
      name: loose(c.name),
      description: loose(c.description),
      type,
      options,
      optionsText: options.join(", "),
      itemFields:
        type === "list"
          ? toResultFieldDrafts(Array.isArray(c.item_fields) ? c.item_fields : [])
          : [],
      extra: Object.fromEntries(Object.entries(c).filter(([k]) => !MODELLED.includes(k))),
    };
  });
}

export function toResultFields(drafts: ResultFieldDraft[]): ResultColumn[] {
  return drafts.map((d) => {
    // What the form does not model goes first: the fields it does model win.
    const base = {
      ...d.extra,
      name: loose(d.name).trim(),
      description: loose(d.description).trim(),
      type: d.type,
    };
    if (d.type === "list") return { ...base, item_fields: toResultFields(d.itemFields ?? []) };
    if (d.type !== "choice") return base;
    return { ...base, options: [...(d.options ?? [])] };
  });
}

function fieldValid(c: ResultColumn, nested: boolean): boolean {
  if (c.name === "") return false;
  if (c.type === "choice")
    return !!c.options && c.options.length >= 1 && c.options.length <= MAX_CHOICE_OPTIONS;
  if (c.type === "list") {
    const items = c.item_fields ?? [];
    return (
      !nested &&
      items.length >= 1 &&
      items.length <= MAX_RESULT_COLUMNS &&
      items.every((f) => fieldValid(f, true))
    );
  }
  return true;
}

/** At least one field, each named, a choice with 1 to 20 options, a list with
 *  1 to 10 such fields per item (none of them a list). */
export function resultFieldsValid(fields: ResultColumn[]): boolean {
  return fields.length >= 1 && fields.every((c) => fieldValid(c, false));
}
