// The editor for what an agent hands back: 1 to 10 named, typed result fields,
// a choice with its options. Shared by the batch wizard (one result per row,
// "columns") and a flow's agent stage (one result per stage, "fields").

import type { ReactNode } from "react";
import { Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useT } from "@/lib/i18n";
import {
  MAX_CHOICE_OPTIONS,
  MAX_RESULT_COLUMNS,
  type ResultColumn,
  type ResultColumnType,
} from "@/lib/agent-batches";

type Tr = (en: string, de: string) => string;

const TYPES: ResultColumnType[] = ["string", "number", "boolean", "date", "choice"];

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

const NOUNS = {
  column: {
    item: ["Result column", "Ergebnisspalte"],
    remove: ["Remove column", "Spalte entfernen"],
    add: ["Add column", "Spalte hinzufügen"],
    hint: ["What should this column hold?", "Was soll diese Spalte enthalten?"],
  },
  field: {
    item: ["Result field", "Ergebnisfeld"],
    remove: ["Remove field", "Feld entfernen"],
    add: ["Add field", "Feld hinzufügen"],
    hint: ["What should this field hold?", "Was soll dieses Feld enthalten?"],
  },
} as const;

export function ResultFieldsEditor({
  value,
  onChange,
  noun = "column",
  actions,
}: {
  value: ResultFieldDraft[];
  onChange: (value: ResultFieldDraft[]) => void;
  /** What the person calls an entry: a batch's "column", a flow stage's "field". */
  noun?: "column" | "field";
  /** Shown to the right of the add button (a wizard's Back and Next). */
  actions?: ReactNode;
}) {
  const t = useT();
  const n = NOUNS[noun];
  const [itemEn, itemDe] = n.item;
  const patch = (i: number, over: Partial<ResultFieldDraft>) =>
    onChange(value.map((c, j) => (j === i ? { ...c, ...over } : c)));

  return (
    <>
      {value.map((c, i) => (
        <div key={i} className="space-y-2 rounded-md border border-border p-3">
          <div className="flex gap-2">
            <Input
              aria-label={t(`${itemEn} ${i + 1} name`, `${itemDe} ${i + 1} Name`)}
              placeholder={t("Name", "Name")}
              value={c.name}
              maxLength={100}
              onChange={(e) => patch(i, { name: e.target.value })}
            />
            <select
              aria-label={t(`${itemEn} ${i + 1} type`, `${itemDe} ${i + 1} Typ`)}
              className="h-9 rounded-md border border-border bg-background px-2 text-sm"
              value={c.type}
              onChange={(e) => patch(i, { type: e.target.value as ResultColumnType })}
            >
              {TYPES.map((ty) => (
                <option key={ty} value={ty}>
                  {typeLabel(ty, t)}
                </option>
              ))}
            </select>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={t(n.remove[0], n.remove[1])}
              disabled={value.length <= 1}
              onClick={() => onChange(value.filter((_, j) => j !== i))}
            >
              <Trash2 className="h-4 w-4" />
            </Button>
          </div>
          <Input
            aria-label={t(`${itemEn} ${i + 1} description`, `${itemDe} ${i + 1} Beschreibung`)}
            placeholder={t(n.hint[0], n.hint[1])}
            value={c.description}
            onChange={(e) => patch(i, { description: e.target.value })}
          />
          {c.type === "choice" && (
            <Input
              aria-label={t(`${itemEn} ${i + 1} options`, `${itemDe} ${i + 1} Optionen`)}
              placeholder={t("Options, separated by commas", "Optionen, durch Kommas getrennt")}
              value={c.optionsText}
              onChange={(e) => patch(i, { optionsText: e.target.value })}
            />
          )}
        </div>
      ))}
      <div className="flex items-center justify-between">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={value.length >= MAX_RESULT_COLUMNS}
          onClick={() => onChange([...value, emptyResultField()])}
        >
          <Plus className="mr-1 h-4 w-4" />
          {t(n.add[0], n.add[1])}
        </Button>
        {actions}
      </div>
    </>
  );
}

function typeLabel(type: ResultColumnType, t: Tr): string {
  switch (type) {
    case "string":
      return t("Text", "Text");
    case "number":
      return t("Number", "Zahl");
    case "boolean":
      return t("Yes / no", "Ja / Nein");
    case "date":
      return t("Date", "Datum");
    case "choice":
      return t("Choice", "Auswahl");
  }
}
