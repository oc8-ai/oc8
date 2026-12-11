// The editor for what an agent hands back: 1 to 10 named, typed result fields,
// a choice with its options, a list (flow agent stages only) with the fields
// of each item. Shared by the batch wizard (one result per row, "columns") and
// a flow's agent stage (one result per stage, "fields").

import type { ReactNode } from "react";
import { Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useT } from "@/lib/i18n";
import { MAX_RESULT_COLUMNS, type ResultColumnType } from "@/lib/agent-batches";
import { emptyResultField, parseOptions, type ResultFieldDraft } from "@/lib/result-fields";

type Tr = (en: string, de: string) => string;

const SCALAR_TYPES: ResultColumnType[] = ["string", "number", "boolean", "date", "choice"];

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
  item: {
    item: ["item field", "Eintragsfeld"],
    remove: ["Remove item field", "Eintragsfeld entfernen"],
    add: ["Add item field", "Eintragsfeld hinzufügen"],
    hint: ["What should each item hold here?", "Was soll jeder Eintrag hier enthalten?"],
  },
} as const;

export function ResultFieldsEditor({
  value,
  onChange,
  noun = "column",
  actions,
  allowList = false,
  parent,
}: {
  value: ResultFieldDraft[];
  onChange: (value: ResultFieldDraft[]) => void;
  /** What the person calls an entry: a batch's "column", a flow stage's "field". */
  noun?: "column" | "field";
  /** Shown to the right of the add button (a wizard's Back and Next). */
  actions?: ReactNode;
  /** Offer the list type: a flow's agent stage only (a batch row's result is a cell). */
  allowList?: boolean;
  /** Internal: the list field (English, German label) whose item fields these are. */
  parent?: readonly [string, string];
}) {
  const t = useT();
  const n = NOUNS[parent ? "item" : noun];
  const [itemEn, itemDe] = n.item;
  const label = (i: number): [string, string] =>
    parent
      ? [`${parent[0]}, ${itemEn} ${i + 1}`, `${parent[1]}, ${itemDe} ${i + 1}`]
      : [`${itemEn} ${i + 1}`, `${itemDe} ${i + 1}`];
  const types: ResultColumnType[] = allowList ? [...SCALAR_TYPES, "list"] : SCALAR_TYPES;
  const patch = (i: number, over: Partial<ResultFieldDraft>) =>
    onChange(value.map((c, j) => (j === i ? { ...c, ...over } : c)));
  const setType = (i: number, type: ResultColumnType) =>
    patch(
      i,
      type === "list" && value[i].itemFields.length === 0
        ? { type, itemFields: [emptyResultField()] }
        : { type },
    );

  return (
    <>
      {value.map((c, i) => {
        const [en, de] = label(i);
        return (
          <div key={i} className="space-y-2 rounded-md border border-border p-3">
            <div className="flex gap-2">
              <Input
                aria-label={t(`${en} name`, `${de} Name`)}
                placeholder={t("Name", "Name")}
                value={c.name}
                maxLength={100}
                onChange={(e) => patch(i, { name: e.target.value })}
              />
              <select
                aria-label={t(`${en} type`, `${de} Typ`)}
                className="h-9 rounded-md border border-border bg-background px-2 text-sm"
                value={c.type}
                onChange={(e) => setType(i, e.target.value as ResultColumnType)}
              >
                {types.map((ty) => (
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
              aria-label={t(`${en} description`, `${de} Beschreibung`)}
              placeholder={t(n.hint[0], n.hint[1])}
              value={c.description}
              onChange={(e) => patch(i, { description: e.target.value })}
            />
            {c.type === "choice" && (
              <Input
                aria-label={t(`${en} options`, `${de} Optionen`)}
                placeholder={t("Options, separated by commas", "Optionen, durch Kommas getrennt")}
                value={c.optionsText}
                onChange={(e) =>
                  patch(i, {
                    optionsText: e.target.value,
                    options: parseOptions(e.target.value),
                  })
                }
              />
            )}
            {c.type === "list" && allowList && !parent && (
              <div className="space-y-2 border-l-2 border-border pl-3">
                <p className="text-xs text-muted-foreground">
                  {t(
                    "Each item of the list has these fields (1 to 10):",
                    "Jeder Eintrag der Liste hat diese Felder (1 bis 10):",
                  )}
                </p>
                <ResultFieldsEditor
                  value={c.itemFields}
                  onChange={(itemFields) => patch(i, { itemFields })}
                  parent={[en, de]}
                />
              </div>
            )}
          </div>
        );
      })}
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
    case "list":
      return t("List", "Liste");
  }
}
