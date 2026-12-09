// "Start run" on a flow: the start data as key/value rows, then a run of the
// flow's current version. A refusal names the agents or stages it concerns.

import { useState } from "react";
import { toast } from "sonner";
import { Plus, Trash2 } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  describeFlowRefusal,
  startData,
  forEachStartKeys,
  startDataKeyProblem,
  startDataKeys,
  startDataListProblem,
  type FlowRefusal,
} from "@/lib/flows";
import { useStartFlow, type FlowRunDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { RefusalAlert } from "@/components/flows/refusal-alert";

const FIELD = "rounded-md border border-input bg-background px-3 py-2";

type Row = { key: string; value: string };

export function StartFlowDialog({
  open,
  onOpenChange,
  flowName,
  versionId,
  spec,
  agentName,
  onStarted,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  flowName: string;
  versionId: string;
  /** The version's spec: the start fields its texts and conditions read. */
  spec: Record<string, unknown> | undefined;
  agentName: (id: string) => string;
  onStarted: (run: FlowRunDTO) => void;
}) {
  const t = useT();
  const start = useStartFlow();
  const [rows, setRows] = useState<Row[]>(() => {
    const keys = startDataKeys(spec);
    return keys.length > 0 ? keys.map((key) => ({ key, value: "" })) : [{ key: "", value: "" }];
  });
  const [refusal, setRefusal] = useState<FlowRefusal | null>(null);
  const patch = (i: number, over: Partial<Row>) =>
    setRows((all) => all.map((r, j) => (j === i ? { ...r, ...over } : r)));

  const submit = () => {
    const problem =
      startDataKeyProblem(rows, t) ?? startDataListProblem(rows, forEachStartKeys(spec), t);
    if (problem) {
      setRefusal({ message: problem, lines: [] });
      return;
    }
    setRefusal(null);
    start.mutate(
      { versionId, context: startData(rows) },
      {
        onSuccess: (run) => {
          toast.success(t("Flow run started", "Flow-Run gestartet"), { description: flowName });
          onStarted(run);
          onOpenChange(false);
        },
        onError: (error) => setRefusal(describeFlowRefusal(error, t, agentName)),
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t(`Start "${flowName}"`, `"${flowName}" starten`)}</DialogTitle>
          <DialogDescription>
            {t(
              "The start data the stages read as {{field}} and conditions as $.field. A number is stored as a number.",
              "Die Startdaten, die die Stufen als {{feld}} und Bedingungen als $.feld lesen. Eine Zahl wird als Zahl gespeichert.",
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="grid gap-2 text-sm">
          {rows.map((row, i) => (
            <div key={i} className="flex gap-2">
              <input
                aria-label={t(`Start data ${i + 1} key`, `Startdaten ${i + 1} Schlüssel`)}
                placeholder={t("Field", "Feld")}
                value={row.key}
                onChange={(e) => patch(i, { key: e.target.value })}
                className={`${FIELD} flex-1 font-mono text-xs`}
              />
              <input
                aria-label={t(`Start data ${i + 1} value`, `Startdaten ${i + 1} Wert`)}
                placeholder={t("Value", "Wert")}
                value={row.value}
                onChange={(e) => patch(i, { value: e.target.value })}
                className={`${FIELD} flex-1`}
              />
              <button
                type="button"
                aria-label={t(`Remove start data ${i + 1}`, `Startdaten ${i + 1} entfernen`)}
                disabled={rows.length <= 1}
                onClick={() => setRows((all) => all.filter((_, j) => j !== i))}
                className="rounded-md border border-border p-2 text-muted-foreground disabled:opacity-50"
              >
                <Trash2 className="h-4 w-4" />
              </button>
            </div>
          ))}
          <button
            type="button"
            onClick={() => setRows((all) => [...all, { key: "", value: "" }])}
            className="inline-flex items-center gap-1 self-start rounded-md border border-border px-2.5 py-1 text-xs"
          >
            <Plus className="h-3.5 w-3.5" /> {t("Add field", "Feld hinzufügen")}
          </button>
          <p className="text-[11px] text-muted-foreground">
            {t(
              'A list for a "for each item" stage is entered as JSON: ["a", "b"] or [{"name": "a"}, {"name": "b"}].',
              'Eine Liste für eine "Für jeden Eintrag"-Stufe gibst du als JSON ein: ["a", "b"] oder [{"name": "a"}, {"name": "b"}].',
            )}
          </p>
          {refusal && <RefusalAlert refusal={refusal} />}
        </div>
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={() => onOpenChange(false)}
            className="rounded-md border border-border px-3 py-1.5 text-xs"
          >
            {t("Cancel", "Abbrechen")}
          </button>
          <button
            type="button"
            onClick={submit}
            disabled={start.isPending}
            className="rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-50"
          >
            {start.isPending ? t("Starting…", "Wird gestartet…") : t("Start", "Starten")}
          </button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
