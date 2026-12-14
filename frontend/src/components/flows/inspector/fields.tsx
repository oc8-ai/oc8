// What the inspector's fields share: the input look, the translate function's
// type, and the department and handoff type pickers.

import { Building2 } from "lucide-react";
import { useState } from "react";

import { CardPicker } from "@/components/flows/inspector/card-picker";
import { useT } from "@/lib/i18n";

export type Tr = (en: string, de: string) => string;
export type Option = { id: string; name: string };

export const FIELD = "rounded-md border border-input bg-background px-3 py-2";
export const HINT = "text-[11px] text-muted-foreground";

export function DepartmentSelect({
  value,
  onChange,
  departments,
  label,
}: {
  value: string;
  onChange: (id: string) => void;
  departments: Option[];
  label?: string;
}) {
  const t = useT();
  const known = !value || departments.some((d) => d.id === value);
  return (
    <select
      aria-label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className={FIELD}
    >
      <option value="">{t("Select…", "Auswählen…")}</option>
      {!known && (
        // A loaded flow's department this list does not name (yet).
        <option value={value}>{value}</option>
      )}
      {departments.map((d) => (
        <option key={d.id} value={d.id}>
          {d.name}
        </option>
      ))}
    </select>
  );
}

/** From this many departments on, the cards get a search box. */
const SEARCH_FROM = 7;

/** A department as cards, the way a stage's agent is picked. A loaded
 *  flow's department this list does not name (yet) stays shown. */
export function DepartmentCards({
  value,
  onChange,
  departments,
  label,
}: {
  value: string;
  onChange: (id: string) => void;
  departments: Option[];
  label: string;
}) {
  const t = useT();
  const [search, setSearch] = useState("");
  const typed = search.trim().toLowerCase();
  const known = !value || departments.some((d) => d.id === value);
  const shown = [
    ...(known ? [] : [{ id: value, name: value, stale: true }]),
    ...departments.filter((d) => !typed || d.id === value || d.name.toLowerCase().includes(typed)),
  ];
  const icon = <Building2 className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />;
  return (
    <div className="grid gap-1.5">
      {departments.length >= SEARCH_FROM && (
        <input
          type="search"
          aria-label={t(`${label} search`, `${label} suchen`)}
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder={t("Search departments", "Abteilungen suchen")}
          className={FIELD}
        />
      )}
      <CardPicker
        label={label}
        value={value}
        onChange={(id) => onChange(id)}
        empty={t("No department matches.", "Keine Abteilung passt.")}
        options={shown.map((d) => ({ ...d, icon }))}
      />
    </div>
  );
}

/** A registered handoff type, by name. A loaded flow's type that is not (or
 *  no longer) registered stays shown, so the flow opens as it was; the
 *  problems list says to pick another. */
export function HandoffTypeSelect({
  value,
  onChange,
  types,
  label,
}: {
  value: string;
  onChange: (type: string) => void;
  types: string[];
  label?: string;
}) {
  const t = useT();
  const known = !value || types.includes(value);
  return (
    <select
      aria-label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className={FIELD}
    >
      <option value="">{t("Select…", "Auswählen…")}</option>
      {!known && (
        <option value={value}>{t(`${value} (not registered)`, `${value} (nicht angelegt)`)}</option>
      )}
      {types.map((name) => (
        <option key={name} value={name}>
          {name}
        </option>
      ))}
    </select>
  );
}
