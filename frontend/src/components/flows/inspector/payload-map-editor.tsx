// A handoff's payload map: which field of the handed-off work gets which
// value of the run (`payload_map`, target field -> source path such as
// `$.customer` or `$.stages.rate.result.amount`).

import { Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import { FIELD, HINT } from "@/components/flows/inspector/fields";
import { useT } from "@/lib/i18n";

type Row = { target: string; source: string };

const rowsOf = (map: Record<string, string>): Row[] =>
  Object.entries(map).map(([target, source]) => ({ target, source }));

/** The rows as the map publishes them: a row without a target field is not
 *  part of it yet, and of two rows naming one field the later one counts. */
function payloadMapOf(rows: Row[]): Record<string, string> {
  const map: Record<string, string> = {};
  for (const r of rows) {
    const target = r.target.trim();
    if (target) map[target] = r.source.trim();
  }
  return map;
}

const sameMap = (a: Record<string, string>, b: Record<string, string>) =>
  JSON.stringify(Object.entries(a)) === JSON.stringify(Object.entries(b));

export function PayloadMapEditor({
  value,
  onChange,
}: {
  value: Record<string, string>;
  onChange: (map: Record<string, string>) => void;
}) {
  const t = useT();
  const [rows, setRows] = useState<Row[]>(() => rowsOf(value));
  // The map changed elsewhere (an undo): show it as it is now.
  if (!sameMap(payloadMapOf(rows), value)) setRows(rowsOf(value));

  const edit = (next: Row[]) => {
    setRows(next);
    const map = payloadMapOf(next);
    if (!sameMap(map, value)) onChange(map);
  };
  const set = (i: number, over: Partial<Row>) =>
    edit(rows.map((r, j) => (j === i ? { ...r, ...over } : r)));
  const counts = new Map<string, number>();
  for (const r of rows) counts.set(r.target.trim(), (counts.get(r.target.trim()) ?? 0) + 1);

  return (
    <div className="grid gap-1.5" data-testid="payload-map">
      <span>{t("Payload", "Nutzdaten")}</span>
      {rows.map((r, i) => (
        <div key={i} className="grid gap-1">
          <div className="flex items-center gap-1.5">
            <input
              aria-label={t(`Payload field ${i + 1}`, `Nutzdaten-Feld ${i + 1}`)}
              value={r.target}
              placeholder={t("field", "Feld")}
              onChange={(e) => set(i, { target: e.target.value })}
              className={`${FIELD} w-0 flex-1 font-mono text-xs`}
            />
            <span aria-hidden className="text-muted-foreground">
              ←
            </span>
            <input
              aria-label={t(`Payload field ${i + 1} source`, `Nutzdaten-Feld ${i + 1} Quelle`)}
              value={r.source}
              placeholder="$.customer"
              onChange={(e) => set(i, { source: e.target.value })}
              className={`${FIELD} w-0 flex-1 font-mono text-xs`}
            />
            <button
              type="button"
              aria-label={t(`Remove payload field ${i + 1}`, `Nutzdaten-Feld ${i + 1} entfernen`)}
              onClick={() => edit(rows.filter((_, j) => j !== i))}
              className="rounded-md border border-border p-1.5 text-muted-foreground transition hover:border-destructive/50 hover:text-destructive"
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden />
            </button>
          </div>
          {r.target.trim() && (counts.get(r.target.trim()) ?? 0) > 1 && (
            <span className="text-[11px] text-[color:var(--status-error)]">
              {t(
                "This field is named twice; the last row counts.",
                "Dieses Feld kommt zweimal vor; die letzte Zeile gilt.",
              )}
            </span>
          )}
          {r.target.trim() && !r.source.trim() && (
            <span className="text-[11px] text-[color:var(--status-error)]">
              {t(
                "Say where this field's value comes from.",
                "Gib an, woher der Wert dieses Felds kommt.",
              )}
            </span>
          )}
        </div>
      ))}
      <button
        type="button"
        onClick={() => setRows([...rows, { target: "", source: "" }])}
        className="inline-flex items-center gap-1 self-start rounded-md border border-border px-2.5 py-1 text-xs"
      >
        <Plus className="h-3.5 w-3.5" aria-hidden />{" "}
        {t("Add payload field", "Nutzdaten-Feld hinzufügen")}
      </button>
      <span className={HINT}>
        {t(
          "Each field of the handed-off work and where its value comes from: $.<start data field> or $.stages.<stage>.result.<field>. Without fields the work carries no data.",
          "Jedes Feld der übergebenen Arbeit und woher sein Wert kommt: $.<Startdaten-Feld> oder $.stages.<Stufe>.result.<Feld>. Ohne Felder trägt die Arbeit keine Daten.",
        )}
      </span>
    </div>
  );
}
