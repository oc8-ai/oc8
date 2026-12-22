// How many records one run may change (`PUT /departments/{id}/limits`), part
// of a department's tools tab. An empty field is the default, never "no
// limit": that is the checkbox only.
import { useEffect, useState } from "react";
import { Loader2, Save } from "lucide-react";
import { toast } from "sonner";
import { fill } from "@/components/connections/texts";
import { describeGuardrailSaveError } from "@/components/tool-guardrail-table";
import { useDepartmentLimits, useSetDepartmentLimits } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** Empty is the default (null); anything else a whole number from 1. */
function parseRecords(raw: string): number | null | undefined {
  const text = raw.trim();
  if (text === "") return null;
  const n = Number(text);
  return /^[1-9]\d*$/.test(text) && Number.isSafeInteger(n) ? n : undefined;
}

export function RecordsPerRunField({ departmentId }: { departmentId: string }) {
  const t = useT();
  const { data, isError } = useDepartmentLimits(departmentId);
  const setLimits = useSetDepartmentLimits(departmentId);
  const [records, setRecords] = useState("");
  const [noLimit, setNoLimit] = useState(false);
  useEffect(() => {
    if (!data) return;
    setRecords(data.recordsPerRun ? String(data.recordsPerRun) : "");
    setNoLimit(data.recordsPerRun === 0);
  }, [data]);

  if (isError) {
    return (
      <p role="alert" className="mt-5 text-xs text-destructive">
        {t(
          "Could not load how many records one run may change.",
          "Wie viele Datensätze ein Lauf ändern darf, konnte nicht geladen werden.",
        )}
      </p>
    );
  }
  if (!data) return null;

  const value = noLimit ? 0 : parseRecords(records);

  function save() {
    if (value === undefined) return;
    setLimits.mutate(value, {
      onSuccess: () => toast.success(t("Limit saved", "Grenze gespeichert")),
      onError: (error: unknown) => toast.error(describeGuardrailSaveError(error, t)),
    });
  }

  return (
    <div className="mt-5 border-t border-border/60 pt-4">
      <label htmlFor="records-per-run" className="text-sm font-medium">
        {t("Records one run may change", "Datensätze, die ein Lauf ändern darf")}
      </label>
      <p id="records-per-run-help" className="mt-0.5 text-xs text-muted-foreground">
        {fill(
          t(
            "An agent that wants to change more records than this in one run is stopped; if the field is empty, the default of {default} applies.",
            "Ein Agent, der in einem Lauf mehr Datensätze ändern will, wird gestoppt; bleibt das Feld leer, gilt der Standard von {default}.",
          ),
          { default: String(data.defaultRecordsPerRun) },
        )}
      </p>
      <div className="mt-2 flex flex-wrap items-center gap-4">
        <input
          id="records-per-run"
          aria-describedby="records-per-run-help"
          aria-invalid={value === undefined}
          inputMode="numeric"
          value={noLimit ? "" : records}
          placeholder={noLimit ? "" : String(data.defaultRecordsPerRun)}
          disabled={noLimit || setLimits.isPending}
          onChange={(e) => setRecords(e.target.value)}
          className="w-24 rounded-md border border-border bg-background/40 px-2 py-1 text-sm disabled:opacity-60"
        />
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={noLimit}
            disabled={setLimits.isPending}
            onChange={(e) => setNoLimit(e.target.checked)}
          />
          {t("No limit", "Keine Grenze")}
        </label>
        <button
          type="button"
          onClick={save}
          disabled={value === undefined || value === data.recordsPerRun || setLimits.isPending}
          className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-40"
        >
          {setLimits.isPending ? (
            <Loader2 className="h-3 w-3 animate-spin" />
          ) : (
            <Save className="h-3 w-3" />
          )}
          {t("Save", "Speichern")}
        </button>
      </div>
      {value === undefined && (
        <p role="alert" className="mt-1 text-xs text-destructive">
          {t("Enter a whole number from 1.", "Gib eine ganze Zahl ab 1 ein.")}
        </p>
      )}
    </div>
  );
}
