// What the inspector's fields share: the input look, the translate function's
// type, and the department picker.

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
