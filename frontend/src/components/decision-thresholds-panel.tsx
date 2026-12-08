// Models page: how sure a decision has to be, per purpose (`oc8.decide`).
// Below it, a decision model's answer is asked again of the LLM, or, for
// Auto's complexity estimate, the keyword rules decide. An empty field is the
// default; only `model:manage` (who also picks the decision model) saves.
import { useState } from "react";
import { Gauge, Loader2, RotateCcw, Save } from "lucide-react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { ApiError } from "@/lib/api";
import {
  useDecisionThresholds,
  useUpdateDecisionThresholds,
  type DecisionThresholdsDTO,
} from "@/lib/decision-thresholds";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";

type Form = Record<string, string>;

function formOf(data: DecisionThresholdsDTO): Form {
  return Object.fromEntries(
    data.thresholds.map((row) => [row.purpose, row.overridden ? String(row.value) : ""]),
  );
}

function sameForm(a: Form, b: Form): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  return [...keys].every((k) => (a[k] ?? "").trim() === (b[k] ?? ""));
}

/** The threshold in `raw`, null for the default, undefined when invalid. */
function valueOf(raw: string, min: number, max: number): number | null | undefined {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  const value = Number(trimmed);
  return Number.isFinite(value) && value >= min && value <= max ? value : undefined;
}

const FIELD =
  "w-24 rounded-md border border-border bg-background/30 px-2 py-1 text-sm text-foreground disabled:opacity-60";

export function DecisionThresholdsPanel() {
  const t = useT();
  const may = useMay();
  const canView = may("model:view");
  const canManage = may("model:manage");
  const { data } = useDecisionThresholds(canView);
  const update = useUpdateDecisionThresholds();
  const [form, setForm] = useState<Form>({});
  // The form starts from what the server says, and follows it while nobody
  // is editing: a refetch never overwrites a change in progress.
  const [seen, setSeen] = useState<DecisionThresholdsDTO | undefined>(undefined);
  const dirty = !!seen && !sameForm(form, formOf(seen));
  if (data && data !== seen) {
    setSeen(data);
    if (!dirty) setForm(formOf(data));
  }

  if (!canView) return null;

  const labels: Record<string, string> = {
    "trigger.precondition": t("Trigger conditions", "Trigger-Bedingungen"),
    "router.complexity": t(
      "Auto mode: how demanding a message is",
      "Auto-Modus: wie anspruchsvoll eine Nachricht ist",
    ),
  };
  const min = data?.min ?? 0.5;
  const max = data?.max ?? 0.99;
  const values = Object.fromEntries(
    Object.entries(form).map(([purpose, raw]) => [purpose, valueOf(raw, min, max)]),
  );
  const valid = Object.values(values).every((v) => v !== undefined);
  const disabled = !canManage || !data;

  async function save() {
    if (!valid) return;
    try {
      const saved = await update.mutateAsync({
        thresholds: values as Record<string, number | null>,
      });
      setSeen(saved);
      setForm(formOf(saved));
      toast.success(t("Decision thresholds saved", "Entscheidungsschwellen gespeichert"));
    } catch (error) {
      toast.error(
        error instanceof ApiError && error.status === 422
          ? error.message
          : t(
              "Could not save the decision thresholds.",
              "Entscheidungsschwellen konnten nicht gespeichert werden.",
            ),
      );
    }
  }

  return (
    <Panel id="decision-thresholds" className="p-5">
      <header className="flex items-start gap-3">
        <div className="grid h-9 w-9 place-items-center rounded-md bg-primary/15 text-primary">
          <Gauge className="h-4 w-4" aria-hidden />
        </div>
        <div>
          <h3 className="font-serif text-lg">
            {t("Decision thresholds", "Entscheidungsschwellen")}
          </h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {t(
              "How sure a decision must be to count. Below it, a trigger condition is asked again of the agent's model, and Auto uses its keyword rules. Leave a field empty for the default.",
              "Wie sicher eine Entscheidung sein muss, um zu zählen. Darunter wird eine Trigger-Bedingung erneut dem Modell des Agenten gestellt, und Auto nutzt seine Stichwortregeln. Lass ein Feld leer für den Standard.",
            )}
          </p>
        </div>
      </header>
      <div className="mt-4 space-y-3">
        {(data?.thresholds ?? []).map((row) => {
          const label = labels[row.purpose] ?? row.purpose;
          const raw = form[row.purpose] ?? "";
          const invalid = values[row.purpose] === undefined;
          const id = `decision-threshold-${row.purpose}`;
          return (
            <div key={row.purpose} className="flex flex-wrap items-center gap-3">
              <label htmlFor={id} className="min-w-56 flex-1 text-sm text-foreground">
                {label}
              </label>
              <input
                id={id}
                type="number"
                min={min}
                max={max}
                step={0.01}
                value={raw}
                placeholder={String(row.default)}
                disabled={disabled}
                aria-invalid={invalid || undefined}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, [row.purpose]: event.target.value }))
                }
                className={FIELD}
              />
              <span className="text-xs text-muted-foreground">
                {t("Default", "Standard")}: {row.default}
              </span>
              {canManage && (
                <button
                  type="button"
                  onClick={() => setForm((prev) => ({ ...prev, [row.purpose]: "" }))}
                  disabled={disabled || raw === ""}
                  aria-label={`${t("Reset to the default", "Auf den Standard zurücksetzen")} (${label})`}
                  className="inline-flex items-center gap-1 rounded-md border border-border bg-background/40 px-2 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-40"
                >
                  <RotateCcw className="h-3 w-3" aria-hidden />
                  {t("Reset", "Zurücksetzen")}
                </button>
              )}
            </div>
          );
        })}
        {!valid && (
          <p className="text-xs text-[color:var(--status-error)]">
            {t("Use a value from 0.5 to 0.99.", "Nutze einen Wert von 0,5 bis 0,99.")}
          </p>
        )}
        {canManage && (
          <button
            type="button"
            onClick={() => void save()}
            disabled={disabled || !dirty || !valid || update.isPending}
            className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-40"
          >
            {update.isPending ? (
              <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
            ) : (
              <Save className="h-3 w-3" aria-hidden />
            )}
            {t("Save", "Speichern")}
          </button>
        )}
      </div>
    </Panel>
  );
}
