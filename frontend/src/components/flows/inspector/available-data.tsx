// What a stage may read, grouped by where it comes from: the start data, the
// current item (a for-each stage), the repeat (inside a round set) and each
// earlier stage's result fields. A click puts the placeholder at the cursor
// of the field being written, so nobody types a path.

import { useState } from "react";

import type { DataGroup } from "@/components/flows/inspector/data-groups";
import { useT } from "@/lib/i18n";

/** The groups as a list of chips, each inserting its placeholder (`format`),
 *  and a start data field typed in by name. */
export function AvailableData({
  groups,
  format,
  onInsert,
  fieldLabel,
  insertLabel,
  label,
}: {
  groups: DataGroup[];
  format: (path: string) => string;
  onInsert: (path: string) => void;
  /** The start data field input's and its button's names. */
  fieldLabel: string;
  insertLabel: string;
  /** The list's name. */
  label?: string;
}) {
  const t = useT();
  const [key, setKey] = useState("");
  return (
    <div
      role="group"
      aria-label={label ?? t("Available data", "Verfügbare Daten")}
      className="grid gap-1.5 rounded-md border border-border bg-background/40 p-2 text-xs"
    >
      <span className="text-[11px] font-medium text-muted-foreground">
        {label ?? t("Available data", "Verfügbare Daten")}
      </span>
      {groups.map((g) => (
        <div key={g.key} className="flex min-w-0 flex-wrap items-center gap-1">
          <span className="mr-0.5 max-w-full truncate text-[11px] text-muted-foreground">
            {g.name} ›
          </span>
          {g.fields.map((f) => (
            <button
              key={f.path}
              type="button"
              aria-label={`${g.name} › ${f.field}`}
              title={format(f.path)}
              onClick={() => onInsert(f.path)}
              className="max-w-full truncate rounded-full border border-border bg-background px-2 py-0.5 font-mono text-[11px] text-primary hover:border-primary/50"
            >
              {f.field}
            </button>
          ))}
          {g.key === "start" && (
            <span className="inline-flex min-w-0 items-center gap-1">
              <input
                aria-label={fieldLabel}
                placeholder={t("field, e.g. budget_eur", "Feld, z. B. budget_eur")}
                value={key}
                onChange={(e) => setKey(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && key.trim()) {
                    e.preventDefault();
                    onInsert(key.trim());
                    setKey("");
                  }
                }}
                className="w-36 min-w-0 rounded-md border border-input bg-background px-2 py-0.5 font-mono text-[11px]"
              />
              <button
                type="button"
                disabled={!key.trim()}
                onClick={() => {
                  onInsert(key.trim());
                  setKey("");
                }}
                className="rounded-md border border-border px-2 py-0.5 disabled:opacity-50"
              >
                {insertLabel}
              </button>
            </span>
          )}
        </div>
      ))}
    </div>
  );
}
