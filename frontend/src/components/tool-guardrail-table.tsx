import { Fragment, useState } from "react";
import { Plus } from "lucide-react";
import { useT } from "@/lib/i18n";
import { ApiError } from "@/lib/api";
import { fill } from "@/components/connections/texts";
import type { McpConnection } from "@/lib/hooks";
import type { GuardrailValue } from "@/components/guardrail-preset-picker";
import { ToolGuardrailEditorPanel } from "@/components/tool-guardrail-editor-panel";
import { AddToolPicker } from "@/components/add-tool-picker";

// `api.ts`'s `ApiError.message` is `JSON.stringify(detail)` whenever the
// backend's `detail` isn't already a plain string -- both `PUT
// /departments/{id}/tools` and `PUT /agents/{id}/narrowing` return one of
// two structured shapes on 422, and a bare "couldn't save" toast leaves the
// operator unable to tell "the department's own ceiling doesn't allow this"
// (a normal, expected tightening-rule rejection they can act on) apart from
// a real bug. Falls back to the raw message for anything else -- including
// a genuine network failure, which has no JSON to parse in the first place.
export function describeGuardrailSaveError(
  error: unknown,
  t: (en: string, de: string) => string,
): string {
  // A 403 here is always `require_agent_write`/`authorize_agent_write`
  // (`api/deps.py`) refusing the write outright -- its `detail` is an
  // engineer-facing string like "requires permission: agent:manage", never
  // the operator's business language. Shown as a fixed, translated line
  // instead of leaking that string, same as the RLS-denial 403s these share
  // a shape with.
  if (error instanceof ApiError && error.status === 403) {
    return t(
      "This action is blocked by an OC8 security policy.",
      "Diese Aktion ist durch eine OC8-Sicherheitsrichtlinie gesperrt.",
    );
  }
  const raw = error instanceof Error ? error.message : String(error);
  let detail: unknown;
  try {
    detail = JSON.parse(raw);
  } catch {
    return raw || t("Couldn't save guardrails", "Guardrails konnten nicht gespeichert werden");
  }
  if (detail && typeof detail === "object" && "error" in detail) {
    const kind = (detail as { error: unknown }).error;
    const violations = (detail as { violations?: unknown }).violations;
    if (kind === "narrowing_exceeds_frame" && Array.isArray(violations) && violations.length > 0) {
      const first = violations[0] as { tool_key?: string; reason?: string };
      return t(
        `The department doesn't allow this for ${first.tool_key}: ${first.reason}`,
        `Das Department erlaubt das nicht für ${first.tool_key}: ${first.reason}`,
      );
    }
    if (kind === "connection_not_available") {
      return fill(
        t(
          "The connection chosen for {tool} can't be used here. Choose another one, or ask an administrator.",
          "Die für {tool} gewählte Verbindung kann hier nicht genutzt werden. Wähl eine andere oder frag einen Administrator.",
        ),
        { tool: String((detail as { tool?: unknown }).tool ?? "") },
      );
    }
    if (kind === "value_spec_not_supported" && Array.isArray(violations) && violations.length > 0) {
      const first = violations[0] as { connection?: string; field?: string };
      // A missing amount counts as zero, so €0 still asks every time there;
      // only a positive threshold never applies.
      return fill(
        t(
          "{connection} reports no amount, so a euro threshold above €0 never applies to it",
          "{connection} meldet keinen Betrag, daher greift dort keine €-Schwelle über 0 €",
        ),
        { connection: String(first.connection ?? "") },
      );
    }
  }
  return raw || t("Couldn't save guardrails", "Guardrails konnten nicht gespeichert werden");
}

export interface ToolGuardrailRow {
  toolKey: string;
  connection: McpConnection | undefined;
  ownValue: GuardrailValue;
  deviationCount?: { count: number; total: number };
}

/** A frame's tools and their limits, one row per tool, each editable in
 *  place: the admin's personal-department frame (`FrameGuardrailsEditor`).
 *  An agent's own limits are its rules ("Was darf er?"). */
export function ToolGuardrailTable({
  rows,
  addableNames,
  connections,
  onSave,
  onAdd,
  saving,
}: {
  rows: ToolGuardrailRow[];
  addableNames: string[];
  connections: McpConnection[];
  // Resolves `true` on success, `false` on failure -- the row's editor
  // stays open on `false` so a rejected save doesn't also discard the edit
  // the operator was mid-way through.
  onSave: (toolKey: string, next: GuardrailValue) => Promise<boolean>;
  onAdd: (name: string) => void;
  saving: boolean;
}) {
  const t = useT();
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [draft, setDraft] = useState<GuardrailValue | null>(null);

  return (
    <div className="overflow-x-auto rounded-md border border-border">
      <table className="w-full text-left text-sm">
        <thead>
          <tr className="border-b border-border text-[11px] uppercase tracking-wider text-muted-foreground">
            <th className="p-3">{t("Tool", "Tool")}</th>
            <th className="p-3">{t("Rights", "Rechte")}</th>
            <th className="p-3">{t("Approval needed for", "Freigabe nötig für")}</th>
            <th className="p-3">{t("Deviations", "Abweichungen")}</th>
            <th className="p-3" />
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const isEditing = row.toolKey === editingKey;
            return (
              <Fragment key={row.toolKey}>
                <tr className="border-b border-border/60 last:border-0">
                  <td className="p-3 font-medium">{row.toolKey}</td>
                  <td className="p-3 text-xs text-muted-foreground">
                    {[
                      row.ownValue.read && t("Read", "Lesen"),
                      row.ownValue.modify && t("Modify", "Verändern"),
                    ]
                      .filter(Boolean)
                      .join(", ") || "—"}
                  </td>
                  <td className="p-3 text-xs text-muted-foreground">
                    {row.ownValue.approvalActions.join(", ") || "—"}
                    {row.ownValue.approvalEur != null && ` ≥ ${row.ownValue.approvalEur} €`}
                  </td>
                  <td className="p-3 text-xs text-muted-foreground">
                    {row.deviationCount
                      ? t(
                          `${row.deviationCount.count} of ${row.deviationCount.total} agents`,
                          `${row.deviationCount.count} von ${row.deviationCount.total} Agents`,
                        )
                      : "—"}
                  </td>
                  <td className="p-3 text-right">
                    {/* While this row is expanded, the panel below owns Save/Cancel --
                        a second row-level toggle here would be a duplicate control
                        with the identical label and action. */}
                    {!isEditing && (
                      <button
                        type="button"
                        onClick={() => {
                          setDraft(row.ownValue);
                          setEditingKey(row.toolKey);
                        }}
                        className="rounded-md border border-border px-2.5 py-1 text-xs font-medium text-foreground transition hover:bg-accent"
                      >
                        {t("Edit", "Bearbeiten")}
                      </button>
                    )}
                  </td>
                </tr>
                {isEditing && draft && (
                  <tr className="border-b border-border/60 last:border-0">
                    <td className="p-3" colSpan={5}>
                      <ToolGuardrailEditorPanel
                        connection={row.connection}
                        value={draft}
                        onChange={setDraft}
                        onCancel={() => setEditingKey(null)}
                        onSave={async () => {
                          const ok = await onSave(row.toolKey, draft);
                          if (ok) setEditingKey(null);
                        }}
                        saving={saving}
                      />
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
      <div className="border-t border-border p-3">
        <button
          type="button"
          onClick={() => setPickerOpen(true)}
          disabled={addableNames.length === 0}
          className="inline-flex items-center gap-1.5 rounded-md border border-border bg-background/40 px-2.5 py-1.5 text-xs font-medium text-foreground transition hover:bg-background/70 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Plus className="h-3.5 w-3.5" /> {t("Add tool", "Tool hinzufügen")}
        </button>
      </div>

      {pickerOpen && (
        <AddToolPicker
          addableNames={addableNames}
          connections={connections}
          onAdd={(name) => {
            onAdd(name);
            setPickerOpen(false);
          }}
          onClose={() => setPickerOpen(false)}
        />
      )}
    </div>
  );
}
