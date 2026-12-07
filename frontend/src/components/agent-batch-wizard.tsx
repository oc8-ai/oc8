// The new-batch wizard on the agent's Batch tab: upload a sheet, write the
// per-row instruction with {{Column}} placeholders, define the result columns,
// set a token cap, try it on 3 rows, start. Nothing but the upload is saved
// until the person moves on to trying or starting; the server owns the state.

import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Loader2, Upload } from "lucide-react";
import { toast } from "sonner";
import { ResultFieldsEditor } from "@/components/result-fields-editor";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useT } from "@/lib/i18n";
import {
  resultFieldsValid,
  toResultFieldDrafts,
  toResultFields,
  type ResultFieldDraft,
} from "@/lib/result-fields";
import {
  MAX_TOKEN_CAP,
  MIN_TOKEN_CAP,
  batchErrorCode,
  describeBatchError,
  normalizeColumns,
  rowStatusText,
  unknownPlaceholders,
  useAgentBatch,
  useBatchAction,
  useBatchRows,
  useUpdateBatch,
  useUploadBatch,
  type AgentBatch,
  type BatchUpdate,
  type ResultColumn,
} from "@/lib/agent-batches";

type Step = "upload" | "instruction" | "columns" | "run";

export function AgentBatchWizard({
  agentId,
  batch: initial,
  onClose,
  onStarted,
}: {
  agentId: string;
  /** Continue a draft instead of uploading a sheet. */
  batch?: AgentBatch;
  onClose: () => void;
  onStarted: (batch: AgentBatch) => void;
}) {
  const t = useT();
  const [batch, setBatch] = useState<AgentBatch | null>(initial ?? null);
  const [step, setStep] = useState<Step>(initial ? "instruction" : "upload");
  const [instruction, setInstruction] = useState(initial?.instruction ?? "");
  const [columns, setColumns] = useState<ResultFieldDraft[]>(
    toResultFieldDrafts(initial?.resultColumns ?? []),
  );
  const [tokenCap, setTokenCap] = useState(initial?.tokenCap ?? 0);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [versionDialog, setVersionDialog] = useState(false);
  const server = useRef<{
    instruction: string;
    resultColumns: ResultColumn[];
    tokenCap: number;
  } | null>(
    initial
      ? {
          instruction: initial.instruction,
          resultColumns: initial.resultColumns,
          tokenCap: initial.tokenCap,
        }
      : null,
  );

  const batchId = batch?.id ?? "";
  const live = useAgentBatch(agentId, batch?.id ?? null).data ?? batch;
  const upload = useUploadBatch(agentId);
  const update = useUpdateBatch(agentId, batchId);
  const action = useBatchAction(agentId, batchId);
  const busy = upload.isPending || update.isPending || action.isPending;

  const unknown = useMemo(
    () => unknownPlaceholders(instruction, batch?.columns ?? []),
    [instruction, batch],
  );
  const resultColumns = toResultFields(columns);
  const columnsOk = resultFieldsValid(resultColumns);
  const capOk = tokenCap >= MIN_TOKEN_CAP && tokenCap <= MAX_TOKEN_CAP;

  /** PATCH only the fields that really differ from what the server holds: a
   *  content edit on a ready batch drops it back to draft (the rehearsal is
   *  lost), while a cap-only change does not. Columns compare key-order
   *  independent, as the server's JSONB reorders keys. */
  async function save() {
    const base = server.current;
    const body: BatchUpdate = {};
    if (!base || instruction !== base.instruction) body.instruction = instruction;
    if (!base || normalizeColumns(resultColumns) !== normalizeColumns(base.resultColumns))
      body.resultColumns = resultColumns;
    if (!base || tokenCap !== base.tokenCap) body.tokenCap = tokenCap;
    if (Object.keys(body).length === 0) return;
    await update.mutateAsync(body);
    server.current = { instruction, resultColumns, tokenCap };
  }

  async function onFile(file: File | undefined) {
    if (!file) return;
    setUploadError(null);
    try {
      const created = await upload.mutateAsync({ file });
      setBatch(created);
      setTokenCap(created.tokenCap);
      setInstruction(created.instruction);
      setColumns(toResultFieldDrafts(created.resultColumns));
      server.current = {
        instruction: created.instruction,
        resultColumns: created.resultColumns,
        tokenCap: created.tokenCap,
      };
      setStep("instruction");
    } catch (err) {
      setUploadError(describeBatchError(err, t));
    }
  }

  async function rehearse() {
    setVersionDialog(false);
    try {
      await save();
      await action.mutateAsync({ action: "rehearse" });
    } catch (err) {
      toast.error(describeBatchError(err, t));
    }
  }

  async function start(keep: boolean) {
    try {
      await save();
      const started = await action.mutateAsync({ action: "start", keepRehearsedVersion: keep });
      setVersionDialog(false);
      toast.success(t("Batch started", "Batch gestartet"));
      onStarted(started);
    } catch (err) {
      if (batchErrorCode(err) === "version_changed") setVersionDialog(true);
      else toast.error(describeBatchError(err, t));
    }
  }

  const rehearsedNow = !!live && live.status === "ready" && live.versionNo !== null;
  const rehearsing = live?.status === "rehearsing";
  const rehearsalRows = useBatchRows(agentId, batch?.id ?? null, {
    rehearsal: true,
    offset: 0,
    poll: rehearsing,
  });

  const insertPlaceholder = useRef<HTMLTextAreaElement>(null);
  function insert(name: string) {
    const el = insertPlaceholder.current;
    const token = `{{${name}}}`;
    const at = el?.selectionStart ?? instruction.length;
    const to = el?.selectionEnd ?? at;
    setInstruction(instruction.slice(0, at) + token + instruction.slice(to));
    requestAnimationFrame(() => {
      el?.focus();
      el?.setSelectionRange(at + token.length, at + token.length);
    });
  }

  return (
    <div className="space-y-4" data-testid="batch-wizard">
      <div className="flex items-center justify-between">
        <h3 className="font-serif text-lg">{t("New batch", "Neuer Batch")}</h3>
        <Button variant="ghost" size="sm" onClick={onClose}>
          {t("Cancel", "Abbrechen")}
        </Button>
      </div>

      {step === "upload" && (
        <div className="space-y-3">
          <label
            className="flex cursor-pointer flex-col items-center gap-2 rounded-lg border border-dashed border-border p-8 text-center text-sm text-muted-foreground hover:border-primary"
            onDragOver={(e) => e.preventDefault()}
            onDrop={(e) => {
              e.preventDefault();
              void onFile(e.dataTransfer.files[0]);
            }}
          >
            {upload.isPending ? (
              <Loader2 className="h-5 w-5 animate-spin" />
            ) : (
              <Upload className="h-5 w-5" />
            )}
            <span>
              {t(
                "Drop a .csv or .xlsx file here, or click to choose one",
                "Lege eine .csv- oder .xlsx-Datei hier ab oder klicke zum Auswählen",
              )}
            </span>
            <span className="text-xs">
              {t(
                "Up to 5 MB, 1,000 rows and 50 columns. The first row holds the column names.",
                "Bis zu 5 MB, 1.000 Zeilen und 50 Spalten. Die erste Zeile enthält die Spaltennamen.",
              )}
            </span>
            <input
              data-testid="batch-file-input"
              type="file"
              accept=".csv,.xlsx"
              className="sr-only"
              onChange={(e) => {
                void onFile(e.target.files?.[0]);
                e.target.value = "";
              }}
            />
          </label>
          {uploadError && (
            <p role="alert" className="text-sm text-destructive">
              {uploadError}
            </p>
          )}
        </div>
      )}

      {step === "instruction" && batch && (
        <div className="space-y-3">
          <p className="text-sm text-muted-foreground">
            {t(
              "Write what the agent should do for each row. Click a column name to insert it at the cursor.",
              "Schreibe, was der Agent für jede Zeile tun soll. Klicke auf einen Spaltennamen, um ihn an der Cursorposition einzufügen.",
            )}
          </p>
          <div className="overflow-x-auto rounded-md border border-border">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-border bg-muted/40">
                  {batch.columns.map((c) => (
                    <th key={c} className="px-2 py-1.5 font-medium">
                      <button
                        type="button"
                        onClick={() => insert(c)}
                        className="rounded px-1 text-primary hover:underline"
                      >
                        {c}
                      </button>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {batch.preview.slice(0, 5).map((row, i) => (
                  <tr key={i} className="border-b border-border last:border-0">
                    {batch.columns.map((c) => (
                      <td key={c} className="max-w-[16rem] truncate px-2 py-1">
                        {row[c]}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Textarea
            ref={insertPlaceholder}
            aria-label={t("Instruction", "Anweisung")}
            rows={6}
            maxLength={20000}
            value={instruction}
            placeholder={t(
              "Research {{Company}} and summarise what it does.",
              "Recherchiere {{Company}} und fasse zusammen, was das Unternehmen macht.",
            )}
            onChange={(e) => setInstruction(e.target.value)}
          />
          {unknown.length > 0 && (
            <p role="alert" className="text-sm text-destructive">
              {t("Unknown columns", "Unbekannte Spalten")}: {unknown.join(", ")}
            </p>
          )}
          <div className="flex justify-end">
            <Button
              disabled={instruction.trim() === "" || unknown.length > 0}
              onClick={() => setStep("columns")}
            >
              {t("Next", "Weiter")}
            </Button>
          </div>
        </div>
      )}

      {step === "columns" && (
        <div className="space-y-3">
          <p className="text-sm text-muted-foreground">
            {t(
              "Define what the agent hands back for each row. 1 to 10 result columns.",
              "Lege fest, was der Agent für jede Zeile zurückgibt. 1 bis 10 Ergebnisspalten.",
            )}
          </p>
          <ResultFieldsEditor
            value={columns}
            onChange={setColumns}
            actions={
              <div className="flex gap-2">
                <Button variant="outline" onClick={() => setStep("instruction")}>
                  {t("Back", "Zurück")}
                </Button>
                <Button disabled={!columnsOk} onClick={() => setStep("run")}>
                  {t("Next", "Weiter")}
                </Button>
              </div>
            }
          />
        </div>
      )}

      {step === "run" && batch && (
        <div className="space-y-4">
          <div className="space-y-1">
            <label htmlFor="batch-token-cap" className="text-sm font-medium">
              {t("Token cap", "Token-Limit")}
            </label>
            <Input
              id="batch-token-cap"
              type="number"
              min={MIN_TOKEN_CAP}
              max={MAX_TOKEN_CAP}
              value={tokenCap || ""}
              onChange={(e) => setTokenCap(Number(e.target.value))}
            />
            <p className="text-xs text-muted-foreground">
              {t(
                "The batch pauses itself when the rows have used this many tokens. It starts at 50,000 tokens per row; between 1,000 and 100,000,000.",
                "Der Batch pausiert sich selbst, wenn die Zeilen so viele Token verbraucht haben. Voreingestellt sind 50.000 Token pro Zeile; zwischen 1.000 und 100.000.000.",
              )}
            </p>
          </div>

          {(rehearsing || (rehearsalRows.data?.items.length ?? 0) > 0) && (
            <div className="space-y-2" data-testid="batch-rehearsal">
              <h4 className="text-sm font-medium">{t("Trial on 3 rows", "Test mit 3 Zeilen")}</h4>
              <div className="overflow-x-auto rounded-md border border-border">
                <table className="w-full text-left text-xs">
                  <thead>
                    <tr className="border-b border-border bg-muted/40">
                      <th className="px-2 py-1.5">#</th>
                      <th className="px-2 py-1.5">{t("Status", "Status")}</th>
                      {resultColumns.map((c) => (
                        <th key={c.name} className="px-2 py-1.5">
                          {c.name}
                        </th>
                      ))}
                      <th className="px-2 py-1.5">{t("Error", "Fehler")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(rehearsalRows.data?.items ?? []).map((r) => (
                      <tr key={r.index} className="border-b border-border last:border-0">
                        <td className="px-2 py-1">{r.index}</td>
                        <td className="px-2 py-1">{rowStatusText(r.status, t)}</td>
                        {resultColumns.map((c) => (
                          <td key={c.name} className="max-w-[14rem] truncate px-2 py-1">
                            {r.result ? String(r.result[c.name] ?? "") : ""}
                          </td>
                        ))}
                        <td className="px-2 py-1 text-destructive">{r.error}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          <div className="flex flex-wrap justify-between gap-2">
            <Button variant="outline" onClick={() => setStep("columns")}>
              {t("Back", "Zurück")}
            </Button>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                disabled={busy || rehearsing || !capOk}
                onClick={() => void rehearse()}
              >
                {rehearsing && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
                {t("Try on 3 rows", "An 3 Zeilen testen")}
              </Button>
              <Button disabled={busy || rehearsing || !capOk} onClick={() => void start(false)}>
                {rehearsedNow
                  ? t("Start", "Starten")
                  : t("Start without trying", "Ohne Test starten")}
              </Button>
            </div>
          </div>
        </div>
      )}

      {versionDialog &&
        createPortal(
          <div className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-4">
            <div
              role="dialog"
              aria-modal="true"
              aria-label={t("Newer version published", "Neuere Version veröffentlicht")}
              className="w-full max-w-md space-y-4 rounded-xl border border-border bg-panel p-5 shadow-2xl"
            >
              <p className="text-sm">
                {t(
                  "A newer version was published after the test.",
                  "Nach dem Test wurde eine neuere Version veröffentlicht.",
                )}
              </p>
              <div className="flex justify-end gap-2">
                <Button variant="outline" disabled={busy} onClick={() => void rehearse()}>
                  {t("Test again", "Erneut testen")}
                </Button>
                <Button disabled={busy} onClick={() => void start(true)}>
                  {t("Start with the tested version", "Mit der getesteten Version starten")}
                </Button>
              </div>
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}
