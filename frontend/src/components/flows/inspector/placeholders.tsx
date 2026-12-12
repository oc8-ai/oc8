// Clickable placeholders: an earlier stage's result fields, and any key of
// the start data typed in by name.

import { useState } from "react";

import { useT } from "@/lib/i18n";

/** `format` writes a path the way its target reads it: `{{path}}` in text,
 *  `$.path` in a condition. */
export function Placeholders({
  paths,
  format,
  fieldLabel,
  insertLabel,
  onInsert,
}: {
  paths: string[];
  format: (path: string) => string;
  fieldLabel: string;
  insertLabel: string;
  onInsert: (path: string) => void;
}) {
  const t = useT();
  const [key, setKey] = useState("");
  return (
    <div className="flex flex-wrap items-center gap-1.5 text-xs">
      {paths.map((p) => (
        <button
          key={p}
          type="button"
          onClick={() => onInsert(p)}
          className="rounded-full border border-border bg-background/40 px-2 py-0.5 font-mono text-[11px] text-primary hover:border-primary/50"
        >
          {format(p)}
        </button>
      ))}
      <input
        aria-label={fieldLabel}
        placeholder={t("start data field, e.g. budget_eur", "Startdaten-Feld, z. B. budget_eur")}
        value={key}
        onChange={(e) => setKey(e.target.value)}
        className="w-48 rounded-md border border-input bg-background px-2 py-1 font-mono text-[11px]"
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
    </div>
  );
}
