// Renders the `data_table` component (oc8.agent.components.DataTableProps).
// Props arrive as Record<string, unknown> off the wire -- this is the ONE
// place they are trusted into a concrete shape, and only after the backend's
// own pydantic validation (control_tools.py's render_component branch)
// already accepted them. Mirrors run-record-card.tsx's asFields() pattern.

interface DataTableColumn {
  key: string;
  label: string;
}

function asColumns(v: unknown): DataTableColumn[] {
  if (!Array.isArray(v)) return [];
  return v.filter(
    (c): c is DataTableColumn =>
      typeof c === "object" &&
      c !== null &&
      typeof (c as DataTableColumn).key === "string" &&
      typeof (c as DataTableColumn).label === "string",
  );
}

function asRows(v: unknown): Array<Record<string, string>> {
  if (!Array.isArray(v)) return [];
  return v.filter((r): r is Record<string, string> => typeof r === "object" && r !== null);
}

export function DataTable({ props }: { props: Record<string, unknown> }) {
  const title = typeof props.title === "string" ? props.title : "";
  const caption = typeof props.caption === "string" ? props.caption : null;
  const columns = asColumns(props.columns);
  const rows = asRows(props.rows);

  return (
    <section className="overflow-hidden rounded-2xl border border-border bg-card text-sm">
      {title && <div className="px-3.5 pb-1 pt-3 font-semibold">{title}</div>}
      <div className="overflow-x-auto">
        <table className="w-full border-collapse">
          <thead>
            <tr className="border-b border-border text-left text-xs text-muted-foreground">
              {columns.map((c) => (
                <th key={c.key} className="whitespace-nowrap px-3.5 py-2 font-semibold">
                  {c.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, i) => (
              <tr key={i} className="border-b border-border/50 last:border-0">
                {columns.map((c) => (
                  <td key={c.key} className="whitespace-nowrap px-3.5 py-2 tabular-nums">
                    {row[c.key] ?? ""}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {caption && (
        <div className="border-t border-border px-3.5 py-2 text-[11px] text-muted-foreground">
          {caption}
        </div>
      )}
    </section>
  );
}
