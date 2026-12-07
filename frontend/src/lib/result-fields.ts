// Result fields as a form holds them: what an agent hands back, typed by a
// person. Shared by the batch wizard and a flow's agent stage.

import { MAX_CHOICE_OPTIONS, type ResultColumn, type ResultColumnType } from "@/lib/agent-batches";

/** One field as typed: a choice's options are still the comma-separated text. */
export interface ResultFieldDraft {
  name: string;
  description: string;
  type: ResultColumnType;
  optionsText: string;
}

export const emptyResultField = (): ResultFieldDraft => ({
  name: "",
  description: "",
  type: "string",
  optionsText: "",
});

export function toResultFieldDrafts(cols: ResultColumn[]): ResultFieldDraft[] {
  if (cols.length === 0) return [emptyResultField()];
  return cols.map((c) => ({
    name: c.name,
    description: c.description,
    type: c.type,
    optionsText: (c.options ?? []).join(", "),
  }));
}

export function toResultFields(drafts: ResultFieldDraft[]): ResultColumn[] {
  return drafts.map((d) => {
    const base = { name: d.name.trim(), description: d.description.trim(), type: d.type };
    if (d.type !== "choice") return base;
    const options = d.optionsText
      .split(",")
      .map((o) => o.trim())
      .filter(Boolean);
    return { ...base, options };
  });
}

/** At least one field, each named, a choice with 1 to 20 options. */
export function resultFieldsValid(fields: ResultColumn[]): boolean {
  return (
    fields.length >= 1 &&
    fields.every(
      (c) =>
        c.name !== "" &&
        (c.type !== "choice" ||
          (!!c.options && c.options.length >= 1 && c.options.length <= MAX_CHOICE_OPTIONS)),
    )
  );
}
