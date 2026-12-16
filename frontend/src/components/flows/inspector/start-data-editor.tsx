// A flow trigger's start data: which start field gets which value of the
// event (`kunde` <- `$.event.from`), and fixed values every start sets. The
// flow reads them like any start field (`{{kunde}}`), and the event itself
// as `{{event.…}}`.

import { Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import { FIELD, HINT } from "@/components/flows/inspector/fields";
import type { StartDataMapping } from "@/lib/flow-triggers";
import { useT } from "@/lib/i18n";

type Pair = { field: string; value: string };

const EVENT_PREFIX = "$.event.";

/** A path as typed after `$.event.`; the event itself for none. */
function pathOf(typed: string): string {
  const rest = typed.trim().replace(/^(\$\.)?event(\.|$)/, "");
  return rest ? `${EVENT_PREFIX}${rest}` : "$.event";
}

function typedOf(path: string): string {
  return path.replace(/^\$\.event\.?/, "");
}

/** A fixed value as typed: a number, true/false or JSON stays that, any
 *  other text is a text. */
function valueOf(typed: string): unknown {
  const text = typed.trim();
  if (!text) return "";
  try {
    const parsed: unknown = JSON.parse(text);
    return typeof parsed === "string" ? text : parsed;
  } catch {
    return typed;
  }
}

function shownOf(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** The mapping the rows make: a row without a field is not part of it yet. */
function mappingOf(mapped: Pair[], fixed: Pair[]): StartDataMapping {
  const map: Record<string, string> = {};
  for (const r of mapped) if (r.field.trim()) map[r.field.trim()] = pathOf(r.value);
  const values: Record<string, unknown> = {};
  for (const r of fixed) if (r.field.trim()) values[r.field.trim()] = valueOf(r.value);
  return { map, fixed: values };
}

/** The start fields named more than once across both lists. */
function duplicates(mapped: Pair[], fixed: Pair[]): Set<string> {
  const seen = new Set<string>();
  const twice = new Set<string>();
  for (const r of [...mapped, ...fixed]) {
    const field = r.field.trim();
    if (!field) continue;
    if (seen.has(field)) twice.add(field);
    seen.add(field);
  }
  return twice;
}

/** `onChange` gets the mapping and whether it may be saved: a start field
 *  named twice may not (only one value would count). */
export function StartDataEditor({
  value,
  onChange,
  idPrefix = "start-data",
}: {
  value: StartDataMapping;
  onChange: (next: StartDataMapping, valid: boolean) => void;
  idPrefix?: string;
}) {
  const t = useT();
  const [mapped, setMapped] = useState<Pair[]>(() =>
    Object.entries(value.map).map(([field, path]) => ({ field, value: typedOf(path) })),
  );
  const [fixed, setFixed] = useState<Pair[]>(() =>
    Object.entries(value.fixed).map(([field, v]) => ({ field, value: shownOf(v) })),
  );
  const edit = (nextMapped: Pair[], nextFixed: Pair[]) => {
    setMapped(nextMapped);
    setFixed(nextFixed);
    onChange(mappingOf(nextMapped, nextFixed), duplicates(nextMapped, nextFixed).size === 0);
  };
  const twice = duplicates(mapped, fixed);
  const row = (
    rows: Pair[],
    i: number,
    kind: "mapped" | "fixed",
    labels: { field: string; value: string },
  ) => {
    const set = (over: Partial<Pair>) => {
      const next = rows.map((r, j) => (j === i ? { ...r, ...over } : r));
      if (kind === "mapped") edit(next, fixed);
      else edit(mapped, next);
    };
    const remove = () => {
      const next = rows.filter((_, j) => j !== i);
      if (kind === "mapped") edit(next, fixed);
      else edit(mapped, next);
    };
    return (
      <li key={`${kind}-${i}`} className="flex min-w-0 items-center gap-1">
        <input
          aria-label={labels.field}
          aria-invalid={twice.has(rows[i].field.trim()) || undefined}
          value={rows[i].field}
          placeholder={t("field", "Feld")}
          onChange={(e) => set({ field: e.target.value })}
          className={`${FIELD} w-28 min-w-0 px-2 py-1 font-mono text-[11px]`}
        />
        <span aria-hidden className="shrink-0 text-muted-foreground">
          {kind === "mapped" ? "←" : "="}
        </span>
        {kind === "mapped" && (
          <span aria-hidden className="shrink-0 font-mono text-[11px] text-muted-foreground">
            $.event.
          </span>
        )}
        <input
          aria-label={labels.value}
          value={rows[i].value}
          placeholder={kind === "mapped" ? "from" : t("value", "Wert")}
          onChange={(e) => set({ value: e.target.value })}
          className={`${FIELD} min-w-0 flex-1 px-2 py-1 font-mono text-[11px]`}
        />
        <button
          type="button"
          aria-label={t(`Remove ${labels.field}`, `${labels.field} entfernen`)}
          onClick={remove}
          className="shrink-0 rounded-md p-1 text-muted-foreground hover:text-destructive"
        >
          <Trash2 className="h-3.5 w-3.5" aria-hidden />
        </button>
      </li>
    );
  };
  return (
    <fieldset
      aria-label={t("Start data", "Startdaten")}
      className="grid min-w-0 gap-1.5 rounded-md border border-border p-2"
      id={idPrefix}
    >
      <legend className="px-1 text-[11px] font-medium text-muted-foreground">
        {t("Start data", "Startdaten")}
      </legend>
      <span className={HINT}>
        {t(
          "The event arrives as {{event.…}}. Put parts of it into start fields, or set fixed values.",
          "Das Ereignis kommt als {{event.…}} an. Übernimm Teile davon in Startfelder oder setze feste Werte.",
        )}
      </span>
      {twice.size > 0 && (
        <span role="alert" className="text-[11px] text-[color:var(--status-error)]">
          {t(
            `Each start field once: ${[...twice].join(", ")} is named twice.`,
            `Jedes Startfeld nur einmal: ${[...twice].join(", ")} kommt doppelt vor.`,
          )}
        </span>
      )}
      <span className="text-[11px] font-medium">{t("From the event", "Aus dem Ereignis")}</span>
      <ul className="grid gap-1">
        {mapped.map((_, i) =>
          row(mapped, i, "mapped", {
            field: t(`Start field ${i + 1}`, `Startfeld ${i + 1}`),
            value: t(`Event path ${i + 1}`, `Ereignispfad ${i + 1}`),
          }),
        )}
      </ul>
      <button
        type="button"
        onClick={() => edit([...mapped, { field: "", value: "" }], fixed)}
        className="inline-flex items-center gap-1 self-start rounded-md border border-border px-2 py-0.5 text-[11px] hover:bg-muted/40"
      >
        <Plus className="h-3 w-3" aria-hidden /> {t("Map a field", "Feld übernehmen")}
      </button>
      <span className="text-[11px] font-medium">{t("Fixed values", "Feste Werte")}</span>
      <ul className="grid gap-1">
        {fixed.map((_, i) =>
          row(fixed, i, "fixed", {
            field: t(`Fixed field ${i + 1}`, `Festes Feld ${i + 1}`),
            value: t(`Fixed value ${i + 1}`, `Fester Wert ${i + 1}`),
          }),
        )}
      </ul>
      <button
        type="button"
        onClick={() => edit(mapped, [...fixed, { field: "", value: "" }])}
        className="inline-flex items-center gap-1 self-start rounded-md border border-border px-2 py-0.5 text-[11px] hover:bg-muted/40"
      >
        <Plus className="h-3 w-3" aria-hidden /> {t("Add a fixed value", "Festen Wert hinzufügen")}
      </button>
    </fieldset>
  );
}
