// Renders the `data_table` component (oc8.agent.components.DataTableProps).
// Props arrive as Record<string, unknown> off the wire -- this is the ONE
// place they are trusted into a concrete shape, and only after the backend's
// own pydantic validation (control_tools.py's render_component branch)
// already accepted them. Mirrors run-record-card.tsx's asFields() pattern.
//
// Columns may carry an alignment and a format (number, currency, percent,
// date, badge); headers sort the rows (unless `sortable` is false); a row may
// be tinted by a tone. Every format and tone is looked up in a fixed map --
// nothing the model sends becomes a class name. Cells are text.

import { useContext, useMemo, useState } from "react";
import { ArrowDown, ArrowUp, ArrowUpDown } from "lucide-react";

import { Cited, CitedSources, inWords } from "@/components/cited";
import { useLang } from "@/lib/i18n";
import { cn } from "@/lib/utils";

type Format = "text" | "number" | "currency" | "percent" | "date" | "badge";
type Align = "left" | "right" | "center";

interface DataTableColumn {
  key: string;
  label: string;
  align: Align;
  format: Format;
}

const FORMATS: Record<Format, true> = {
  text: true,
  number: true,
  currency: true,
  percent: true,
  date: true,
  badge: true,
};
const ALIGN: Record<Align, string> = {
  left: "text-left",
  right: "text-right",
  center: "text-center",
};
const ROW_TONE: Record<string, string> = {
  ok: "bg-[var(--tone-ok-bg)]",
  warn: "bg-[var(--tone-warn-bg)]",
  info: "bg-[var(--tone-info-bg)]",
  error: "bg-[var(--tone-error-bg)]",
};

function has<M extends object>(map: M, v: unknown): v is keyof M {
  return typeof v === "string" && Object.prototype.hasOwnProperty.call(map, v);
}

function asColumns(v: unknown): DataTableColumn[] {
  if (!Array.isArray(v)) return [];
  return v
    .filter(
      (c): c is { key: string; label: string; align?: unknown; format?: unknown } =>
        typeof c === "object" &&
        c !== null &&
        typeof (c as DataTableColumn).key === "string" &&
        typeof (c as DataTableColumn).label === "string",
    )
    .map((c) => {
      const format: Format = has(FORMATS, c.format) ? c.format : "text";
      const numeric = format === "number" || format === "currency" || format === "percent";
      const align: Align = has(ALIGN, c.align) ? c.align : numeric ? "right" : "left";
      return { key: c.key, label: c.label, align, format };
    });
}

function asRows(v: unknown): Array<Record<string, string>> {
  if (!Array.isArray(v)) return [];
  return v.filter((r): r is Record<string, string> => typeof r === "object" && r !== null);
}

/** A cell's number, read the way people write them ("1.234,5", "12 %",
 *  "1,234.50 €"), or null. */
export function cellNumber(raw: string): number | null {
  const s = raw.replace(/[^\d.,-]/g, "");
  if (!/\d/.test(s)) return null;
  const lastComma = s.lastIndexOf(",");
  const lastDot = s.lastIndexOf(".");
  let normal = s;
  if (lastComma > lastDot) normal = s.replace(/\./g, "").replace(",", ".");
  else normal = s.replace(/,/g, "");
  const n = Number(normal);
  return Number.isFinite(n) ? n : null;
}

function useCellFormat() {
  const { lang } = useLang();
  const locale = lang === "de" ? "de-DE" : "en-US";
  return useMemo(() => {
    const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
    const money = new Intl.NumberFormat(locale, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium" });
    return (raw: string, format: Format): string => {
      if (!raw) return "";
      if (format === "date") {
        if (!/^\d{4}-\d{2}-\d{2}/.test(raw)) return raw;
        const d = new Date(raw);
        return Number.isNaN(d.getTime()) ? raw : date.format(d);
      }
      // A value that already carries its unit is shown as written.
      if (format === "text" || format === "badge" || /[^\d.,\-\s+]/.test(raw)) return raw;
      const n = cellNumber(raw);
      if (n === null) return raw;
      if (format === "currency") return money.format(n);
      if (format === "percent") return `${number.format(n)} %`;
      return number.format(n);
    };
  }, [locale]);
}

export function DataTable({ props }: { props: Record<string, unknown> }) {
  const title = typeof props.title === "string" ? props.title : "";
  const caption = typeof props.caption === "string" ? props.caption : null;
  const columns = asColumns(props.columns);
  const rows = useMemo(() => asRows(props.rows), [props.rows]);
  const tones = useMemo(
    () => (Array.isArray(props.row_tones) ? props.row_tones : []),
    [props.row_tones],
  );
  const sortable = props.sortable !== false;
  const show = useCellFormat();
  const { sources } = useContext(CitedSources);
  const [sort, setSort] = useState<{ key: string; dir: 1 | -1 } | null>(null);

  const ordered = useMemo(() => {
    const indexed = rows.map((row, i) => ({
      row,
      tone: has(ROW_TONE, tones[i]) ? tones[i] : null,
    }));
    if (!sort) return indexed;
    return [...indexed].sort((a, b) => {
      const x = inWords(String(a.row[sort.key] ?? ""), sources);
      const y = inWords(String(b.row[sort.key] ?? ""), sources);
      const nx = cellNumber(x);
      const ny = cellNumber(y);
      const cmp =
        nx !== null && ny !== null && /^[\d.,\-\s%€$£+]*$/.test(x + y)
          ? nx - ny
          : x.localeCompare(y, undefined, { numeric: true });
      return cmp * sort.dir;
    });
  }, [rows, tones, sort, sources]);

  return (
    <section
      data-component="data_table"
      className="overflow-hidden rounded-2xl border border-border bg-card text-sm"
    >
      {title && (
        <div className="px-3.5 pb-1 pt-3 font-semibold">
          <Cited text={title} />
        </div>
      )}
      <div className="overflow-x-auto">
        <table className="w-full border-collapse">
          <thead>
            <tr className="border-b border-border text-xs text-muted-foreground">
              {columns.map((c) => {
                const active = sort?.key === c.key;
                const Icon = !active ? ArrowUpDown : sort.dir === 1 ? ArrowUp : ArrowDown;
                return (
                  <th
                    key={c.key}
                    scope="col"
                    aria-sort={active ? (sort.dir === 1 ? "ascending" : "descending") : undefined}
                    className={cn("whitespace-nowrap px-3.5 py-2 font-semibold", ALIGN[c.align])}
                  >
                    {sortable && rows.length > 1 ? (
                      <button
                        type="button"
                        onClick={() =>
                          setSort((s) =>
                            s?.key === c.key
                              ? s.dir === 1
                                ? { key: c.key, dir: -1 }
                                : null
                              : { key: c.key, dir: 1 },
                          )
                        }
                        className="inline-flex items-center gap-1 rounded-md hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        {inWords(c.label)}
                        <Icon className={cn("size-3", !active && "opacity-40")} aria-hidden />
                      </button>
                    ) : (
                      inWords(c.label)
                    )}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {ordered.map(({ row, tone }, i) => (
              <tr
                key={i}
                data-tone={tone ?? undefined}
                className={cn("border-b border-border/50 last:border-0", tone && ROW_TONE[tone])}
              >
                {columns.map((c) => {
                  const raw = String(row[c.key] ?? "");
                  const value = raw && <Cited text={raw} show={(part) => show(part, c.format)} />;
                  return (
                    <td
                      key={c.key}
                      className={cn("whitespace-nowrap px-3.5 py-2 tabular-nums", ALIGN[c.align])}
                    >
                      {c.format === "badge" && value ? (
                        <span className="rounded-full bg-muted px-2 py-0.5 text-xs font-medium">
                          {value}
                        </span>
                      ) : (
                        value
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {caption && (
        <div className="border-t border-border px-3.5 py-2 text-[11px] text-muted-foreground">
          <Cited text={caption} />
        </div>
      )}
    </section>
  );
}
