// The Flows page's "New flow" dialog: the trigger, then the stages in order.
// A stage hands work to a department, runs an agent (once, or once per item of
// a list), or asks a department yes or no; a later stage may wait for earlier
// stages' outcomes and read an earlier agent stage's result in its text.

import { useRef, useState } from "react";
import { toast } from "sonner";
import { Plus, Trash2 } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ResultFieldsEditor } from "@/components/result-fields-editor";
import {
  DEFAULT_TOKENS_PER_ITEM,
  MAX_EXPIRY_HOURS,
  MAX_REPEAT_MAX,
  MAX_RETRIES,
  MAX_TIMEOUT_MINUTES,
  MAX_TOKENS_PER_ITEM,
  MIN_EXPIRY_HOURS,
  MIN_REPEAT_MAX,
  MIN_TIMEOUT_MINUTES,
  MIN_TOKENS_PER_ITEM,
  buildFlowSpec,
  flowProblems,
  inRoundSet,
  itemPlaceholders,
  kindLabel,
  listSources,
  newRepeatDraft,
  newStageDraft,
  nextStageId,
  outcomeOptions,
  REPEAT_PLACEHOLDERS,
  repeatBackToOptions,
  repeatProblems,
  repeatRuleProblems,
  repeatWhenOptions,
  resultPlaceholders,
  type RepeatDraft,
  type RetryDraft,
  type StageDraft,
} from "@/components/flows/flow-draft";
import { describeFlowRefusal, useFlowStartableAgents, type FlowRefusal } from "@/lib/flows";
import { useDebouncedValue } from "@/lib/use-debounced-value";
import { usePublishFlow, type FlowStageKind } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { RefusalAlert } from "@/components/flows/refusal-alert";

type Tr = (en: string, de: string) => string;
type Option = { id: string; name: string };

const FIELD = "rounded-md border border-input bg-background px-3 py-2";
/** The items picker's choice for "a start data field". */
const FROM_START = "__start__";

function flowIdFromName(name: string) {
  return name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "")
    .slice(0, 60);
}

export function CreateFlowDialog({
  open,
  onOpenChange,
  departments,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  departments: Option[];
  onCreated: (id: string) => void;
}) {
  const t = useT();
  const publish = usePublishFlow();
  const [name, setName] = useState("");
  const [sourceDepartmentId, setSourceDepartmentId] = useState("");
  const [event, setEvent] = useState("work.requested");
  const [stages, setStages] = useState<StageDraft[]>([newStageDraft("handoff")]);
  const [refusal, setRefusal] = useState<FlowRefusal | null>(null);
  const agentName = (id: string) =>
    stages.flatMap((s) => [s.agent, s.forEach]).find((body) => body.agentId === id && body.name)
      ?.name ?? id;

  // A repeat the server would refuse (shown on its stage) holds the publish.
  const blocking = repeatProblems(stages, t);
  const repeatBlocked = blocking.length > 0;
  const patchStage = (i: number, next: StageDraft) =>
    setStages((all) => all.map((s, j) => (j === i ? next : s)));

  const submit = () => {
    setRefusal(null);
    const problems = flowProblems({ name, fromDepartmentId: sourceDepartmentId, event, stages }, t);
    const id = flowIdFromName(name);
    if (!id && problems.length === 0) {
      problems.push(
        t(
          "Give the flow a name with letters or digits.",
          "Gib dem Flow einen Namen mit Buchstaben oder Ziffern.",
        ),
      );
    }
    if (problems.length > 0) {
      toast.error(problems[0]);
      return;
    }
    publish.mutate(
      { spec: buildFlowSpec({ id, event, fromDepartmentId: sourceDepartmentId, stages }, "1.0.0") },
      {
        onSuccess: (created) => {
          toast.success(t("Flow published", "Flow veröffentlicht"), { description: created.name });
          onCreated(created.flowId);
          setName("");
          setStages([newStageDraft("handoff")]);
          onOpenChange(false);
        },
        onError: (error) => setRefusal(describeFlowRefusal(error, t, agentName)),
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t("Create flow", "Flow erstellen")}</DialogTitle>
          <DialogDescription>
            {t(
              "Stages hand work to a department, run an agent (once or for each item of a list), or ask a department yes or no. A stage without a predecessor starts with the run.",
              "Stufen übergeben Arbeit an eine Abteilung, lassen einen Agenten laufen (einmal oder für jeden Eintrag einer Liste) oder fragen eine Abteilung nach Ja oder Nein. Eine Stufe ohne Vorgänger startet mit dem Run.",
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="grid gap-3 text-sm">
          <label className="grid gap-1.5">
            <span>{t("Flow name", "Flow-Name")}</span>
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={t("Customer onboarding", "Kunden-Onboarding")}
              className={FIELD}
              autoFocus
            />
          </label>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="grid gap-1.5">
              <span>{t("From department", "Von Abteilung")}</span>
              <DepartmentSelect
                value={sourceDepartmentId}
                onChange={setSourceDepartmentId}
                departments={departments}
              />
            </label>
            <label className="grid gap-1.5">
              <span>{t("Trigger event", "Auslöser-Ereignis")}</span>
              <input value={event} onChange={(e) => setEvent(e.target.value)} className={FIELD} />
            </label>
          </div>

          {stages.map((stage, i) => (
            <StageEditor
              key={stage.key}
              index={i}
              stage={stage}
              stages={stages}
              departments={departments}
              onChange={(next) => patchStage(i, next)}
              onRemove={
                stages.length > 1
                  ? () => setStages((all) => all.filter((_, j) => j !== i))
                  : undefined
              }
            />
          ))}
          <button
            type="button"
            onClick={() => setStages((all) => [...all, newStageDraft(nextStageId(all))])}
            className="inline-flex items-center gap-1 self-start rounded-md border border-border px-2.5 py-1 text-xs"
          >
            <Plus className="h-3.5 w-3.5" /> {t("Add stage", "Stufe hinzufügen")}
          </button>

          {refusal && <RefusalAlert refusal={refusal} />}
          {repeatBlocked && (
            <ul data-testid="repeat-problems" className="grid gap-0.5 text-[11px]">
              {blocking.map((p) => (
                <li key={p} className="text-[color:var(--status-error)]">
                  {p}
                </li>
              ))}
            </ul>
          )}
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
            disabled={publish.isPending || departments.length === 0 || repeatBlocked}
            className="rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground disabled:opacity-50"
          >
            {publish.isPending
              ? t("Publishing…", "Wird veröffentlicht…")
              : t("Publish flow", "Flow veröffentlichen")}
          </button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function DepartmentSelect({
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
  return (
    <select
      aria-label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className={FIELD}
    >
      <option value="">{t("Select…", "Auswählen…")}</option>
      {departments.map((d) => (
        <option key={d.id} value={d.id}>
          {d.name}
        </option>
      ))}
    </select>
  );
}

function StageEditor({
  index,
  stage,
  stages,
  departments,
  onChange,
  onRemove,
}: {
  index: number;
  stage: StageDraft;
  stages: StageDraft[];
  departments: Option[];
  onChange: (next: StageDraft) => void;
  onRemove?: () => void;
}) {
  const t = useT();
  const n = index + 1;
  const label = (en: string, de: string) => t(`Stage ${n} ${en}`, `Stufe ${n} ${de}`);
  const outcomes = outcomeOptions(stages, index);
  const set = <K extends "handoff" | "agent" | "forEach" | "approval">(
    key: K,
    over: Partial<StageDraft[K]>,
  ) => onChange({ ...stage, [key]: { ...stage[key], ...over } });

  // Where a placeholder goes: an agent's or a for-each stage's instruction,
  // an approval's title or detail (whichever had the focus last), or the
  // condition.
  const instructionRef = useRef<HTMLTextAreaElement>(null);
  const titleRef = useRef<HTMLInputElement>(null);
  const detailRef = useRef<HTMLTextAreaElement>(null);
  const conditionRef = useRef<HTMLInputElement>(null);
  const [approvalTarget, setApprovalTarget] = useState<"title" | "detail">("detail");
  type Target = "instruction" | "title" | "detail" | "condition";
  const targets: Record<
    Target,
    {
      ref: { current: HTMLInputElement | HTMLTextAreaElement | null };
      value: string;
      write: (v: string) => void;
    }
  > = {
    instruction:
      stage.kind === "for_each"
        ? {
            ref: instructionRef,
            value: stage.forEach.instruction,
            write: (v) => set("forEach", { instruction: v }),
          }
        : {
            ref: instructionRef,
            value: stage.agent.instruction,
            write: (v) => set("agent", { instruction: v }),
          },
    title: {
      ref: titleRef,
      value: stage.approval.title,
      write: (v) => set("approval", { title: v }),
    },
    detail: {
      ref: detailRef,
      value: stage.approval.detail,
      write: (v) => set("approval", { detail: v }),
    },
    condition: {
      ref: conditionRef,
      value: stage.condition,
      write: (v) => onChange({ ...stage, condition: v }),
    },
  };
  function insertInto(target: Target, token: string) {
    const { ref, value, write } = targets[target];
    const el = ref.current;
    const at = el?.selectionStart ?? value.length;
    const to = el?.selectionEnd ?? at;
    write(value.slice(0, at) + token + value.slice(to));
    requestAnimationFrame(() => {
      el?.focus();
      el?.setSelectionRange(at + token.length, at + token.length);
    });
  }
  const insertText = (path: string) =>
    insertInto(
      stage.kind === "agent" || stage.kind === "for_each" ? "instruction" : approvalTarget,
      `{{${path}}}`,
    );
  const insertCondition = (path: string) => insertInto("condition", `$.${path}`);
  // Inside a repeat's round set a text may also read the repeat.
  const paths = [
    ...(inRoundSet(stages, index) ? REPEAT_PLACEHOLDERS : []),
    ...resultPlaceholders(stages, index),
  ];
  const conditionPaths = resultPlaceholders(stages, index, { condition: true });
  const sources = listSources(stages, index);

  return (
    <fieldset
      data-testid={`stage-${n}`}
      className="grid gap-3 rounded-xl border border-border bg-panel/50 p-3"
    >
      <legend className="px-1 text-[10px] uppercase tracking-widest text-muted-foreground">
        {t(`Stage ${n}`, `Stufe ${n}`)}
      </legend>
      <div className="flex items-end gap-2">
        <label className="grid flex-1 gap-1.5">
          <span>{t("Stage id", "Stufen-ID")}</span>
          <input
            aria-label={label("id", "ID")}
            value={stage.id}
            onChange={(e) => onChange({ ...stage, id: e.target.value })}
            className={`${FIELD} font-mono text-xs`}
          />
        </label>
        <label className="grid flex-1 gap-1.5">
          <span>{t("Kind", "Art")}</span>
          <select
            aria-label={label("kind", "Art")}
            value={stage.kind}
            onChange={(e) => onChange({ ...stage, kind: e.target.value as FlowStageKind })}
            className={FIELD}
          >
            {(["handoff", "agent", "for_each", "approval"] as const).map((k) => (
              <option key={k} value={k}>
                {kindLabel(k, t)}
              </option>
            ))}
          </select>
        </label>
        {onRemove && (
          <button
            type="button"
            onClick={onRemove}
            aria-label={label("remove", "entfernen")}
            className="rounded-md border border-border p-2 text-muted-foreground transition hover:border-destructive/50 hover:text-destructive"
          >
            <Trash2 className="h-4 w-4" />
          </button>
        )}
      </div>

      {stage.kind === "handoff" && (
        <>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="grid gap-1.5">
              <span>{t("To department", "An Abteilung")}</span>
              <DepartmentSelect
                label={label("to department", "an Abteilung")}
                value={stage.handoff.toDepartmentId}
                onChange={(id) => set("handoff", { toDepartmentId: id })}
                departments={departments}
              />
            </label>
            <label className="grid gap-1.5">
              <span>{t("Handoff type", "Übergabetyp")}</span>
              <input
                aria-label={label("handoff type", "Übergabetyp")}
                value={stage.handoff.type}
                onChange={(e) => set("handoff", { type: e.target.value })}
                className={FIELD}
              />
            </label>
          </div>
          <label className="grid gap-1.5">
            <span>{t("Gate", "Gate")}</span>
            <select
              aria-label={label("gate", "Gate")}
              value={stage.handoff.gate}
              onChange={(e) => set("handoff", { gate: e.target.value })}
              className={FIELD}
            >
              <option value="auto">{t("Automatic", "Automatisch")}</option>
              <option value="approval">{t("Requires approval", "Erfordert Freigabe")}</option>
            </select>
          </label>
        </>
      )}

      {stage.kind === "agent" && (
        <>
          <div className="grid gap-1.5">
            <span>{t("Agent", "Agent")}</span>
            <AgentPicker
              label={label}
              agentId={stage.agent.agentId}
              agentName={stage.agent.name}
              onChange={(agentId, name) => set("agent", { agentId, name })}
            />
            <span className="text-[11px] text-muted-foreground">
              {t(
                "Only published agents on a built-in runtime that you may start. The first 50 by name; type to search.",
                "Nur veröffentlichte Agenten mit eingebauter Laufzeit, die du starten darfst. Die ersten 50 nach Name; tippe, um zu suchen.",
              )}
            </span>
          </div>
          <label className="grid gap-1.5">
            <span>{t("Instruction", "Anweisung")}</span>
            <textarea
              ref={instructionRef}
              aria-label={label("instruction", "Anweisung")}
              rows={4}
              value={stage.agent.instruction}
              placeholder={t(
                "Rate the lead {{company}} for a budget of {{budget_eur}} EUR.",
                "Bewerte den Lead {{company}} für ein Budget von {{budget_eur}} EUR.",
              )}
              onChange={(e) => set("agent", { instruction: e.target.value })}
              className={FIELD}
            />
          </label>
          <Placeholders
            paths={paths}
            format={(p) => `{{${p}}}`}
            fieldLabel={label("start data field", "Startdaten-Feld")}
            insertLabel={t("Insert", "Einfügen")}
            onInsert={insertText}
          />
          <p className="text-xs text-muted-foreground">
            {t(
              "What the agent hands back: 1 to 10 result fields. Later stages can read them.",
              "Was der Agent zurückgibt: 1 bis 10 Ergebnisfelder. Spätere Stufen können sie lesen.",
            )}
          </p>
          <ResultFieldsEditor
            noun="field"
            allowList
            value={stage.agent.fields}
            onChange={(fields) => set("agent", { fields })}
          />
          <RetryInputs
            label={label}
            per="attempt"
            value={stage.agent}
            onChange={(over) => set("agent", over)}
          />
        </>
      )}

      {stage.kind === "for_each" && (
        <>
          <div className="grid gap-1.5">
            <span>{t("Agent", "Agent")}</span>
            <AgentPicker
              label={label}
              agentId={stage.forEach.agentId}
              agentName={stage.forEach.name}
              onChange={(agentId, name) => set("forEach", { agentId, name })}
            />
            <span className="text-[11px] text-muted-foreground">
              {t(
                "Runs once per item, one item at a time. Only published agents on a built-in runtime that you may start.",
                "Läuft einmal pro Eintrag, einer nach dem anderen. Nur veröffentlichte Agenten mit eingebauter Laufzeit, die du starten darfst.",
              )}
            </span>
          </div>
          <div className="grid gap-1.5">
            <span>{t("Items", "Einträge")}</span>
            <select
              aria-label={label("items", "Einträge")}
              value={stage.forEach.itemsFromStart ? FROM_START : stage.forEach.items}
              onChange={(e) =>
                set(
                  "forEach",
                  e.target.value === FROM_START
                    ? { itemsFromStart: true, items: "" }
                    : { itemsFromStart: false, items: e.target.value },
                )
              }
              className={`${FIELD} font-mono text-xs`}
            >
              <option value="">{t("Select…", "Auswählen…")}</option>
              {sources.map((src) => (
                <option key={src.path} value={src.path}>
                  {src.path}
                </option>
              ))}
              {!stage.forEach.itemsFromStart &&
                stage.forEach.items &&
                !sources.some((src) => src.path === stage.forEach.items) && (
                  // A source since renamed or removed: shown, not offered.
                  <option value={stage.forEach.items} disabled>
                    {t(
                      `${stage.forEach.items} (no longer a list)`,
                      `${stage.forEach.items} (keine Liste mehr)`,
                    )}
                  </option>
                )}
              <option value={FROM_START}>{t("A start data field…", "Ein Startdaten-Feld…")}</option>
            </select>
            {stage.forEach.itemsFromStart && (
              <input
                aria-label={label("items start data field", "Einträge Startdaten-Feld")}
                value={stage.forEach.items}
                placeholder={t("e.g. lines", "z. B. positionen")}
                onChange={(e) => set("forEach", { items: e.target.value })}
                className={`${FIELD} font-mono text-xs`}
              />
            )}
            <span className="text-[11px] text-muted-foreground">
              {stage.forEach.itemsFromStart
                ? t(
                    'The start value is a JSON list: ["a", "b"] or [{"name": "a"}]. 1 to 1000 items.',
                    'Der Startwert ist eine JSON-Liste: ["a", "b"] oder [{"name": "a"}]. 1 bis 1000 Einträge.',
                  )
                : t(
                    "A list result field of an earlier agent stage; let this stage wait for it.",
                    "Ein Listen-Ergebnisfeld einer früheren Agenten-Stufe; lass diese Stufe darauf warten.",
                  )}
            </span>
          </div>
          <label className="grid gap-1.5">
            <span>{t("Instruction per item", "Anweisung pro Eintrag")}</span>
            <textarea
              ref={instructionRef}
              aria-label={label("instruction", "Anweisung")}
              rows={4}
              value={stage.forEach.instruction}
              placeholder={t(
                "Find a price for {{item.article}}.",
                "Finde einen Preis für {{item.article}}.",
              )}
              onChange={(e) => set("forEach", { instruction: e.target.value })}
              className={FIELD}
            />
          </label>
          <Placeholders
            paths={[...itemPlaceholders(stages, index), ...paths]}
            format={(p) => `{{${p}}}`}
            fieldLabel={label("start data field", "Startdaten-Feld")}
            insertLabel={t("Insert", "Einfügen")}
            onInsert={insertText}
          />
          <p className="text-xs text-muted-foreground">
            {t(
              "What the agent hands back per item: 1 to 10 result fields, the columns of the stage's table. Later stages read the table and its done, failed and total counts.",
              "Was der Agent pro Eintrag zurückgibt: 1 bis 10 Ergebnisfelder, die Spalten der Tabelle der Stufe. Spätere Stufen lesen die Tabelle und ihre Zahlen done, failed und total.",
            )}
          </p>
          <ResultFieldsEditor
            noun="field"
            value={stage.forEach.fields}
            onChange={(fields) => set("forEach", { fields })}
          />
          <RetryInputs
            label={label}
            per="item"
            value={stage.forEach}
            onChange={(over) => set("forEach", over)}
          />
          <label className="grid gap-1.5">
            <span>{t("Max tokens per item", "Höchstens Tokens pro Eintrag")}</span>
            <input
              type="number"
              aria-label={label("max tokens per item", "Höchstens Tokens pro Eintrag")}
              min={MIN_TOKENS_PER_ITEM}
              max={MAX_TOKENS_PER_ITEM}
              step={10_000}
              value={stage.forEach.maxTokensPerItem}
              placeholder={String(DEFAULT_TOKENS_PER_ITEM)}
              onChange={(e) => set("forEach", { maxTokensPerItem: e.target.value })}
              className={`${FIELD} sm:w-1/2`}
            />
            <span className="text-[11px] text-muted-foreground">
              {t(
                "The stage stops once its items used this many tokens each on average (default 400,000, from 10,000 to 2,000,000); the item running then may go over.",
                "Die Stufe stoppt, sobald ihre Einträge im Schnitt so viele Tokens verbraucht haben (Standard 400.000, von 10.000 bis 2.000.000); der gerade laufende Eintrag kann darüber gehen.",
              )}
            </span>
          </label>
        </>
      )}

      {stage.kind === "approval" && (
        <>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="grid gap-1.5">
              <span>{t("Department that decides", "Entscheidende Abteilung")}</span>
              <DepartmentSelect
                label={label("department", "Abteilung")}
                value={stage.approval.departmentId}
                onChange={(id) => set("approval", { departmentId: id })}
                departments={departments}
              />
            </label>
            <label className="grid gap-1.5">
              <span>{t("Expires after (hours)", "Läuft ab nach (Stunden)")}</span>
              <input
                type="number"
                aria-label={label("expires after (hours)", "läuft ab nach (Stunden)")}
                min={MIN_EXPIRY_HOURS}
                max={MAX_EXPIRY_HOURS}
                value={stage.approval.expiresAfterHours}
                onChange={(e) => set("approval", { expiresAfterHours: Number(e.target.value) })}
                className={FIELD}
              />
            </label>
          </div>
          <label className="grid gap-1.5">
            <span>{t("Title", "Titel")}</span>
            <input
              ref={titleRef}
              aria-label={label("title", "Titel")}
              onFocus={() => setApprovalTarget("title")}
              value={stage.approval.title}
              onChange={(e) => set("approval", { title: e.target.value })}
              className={FIELD}
            />
          </label>
          <label className="grid gap-1.5">
            <span>{t("Detail", "Details")}</span>
            <textarea
              ref={detailRef}
              aria-label={label("detail", "Details")}
              onFocus={() => setApprovalTarget("detail")}
              rows={3}
              value={stage.approval.detail}
              onChange={(e) => set("approval", { detail: e.target.value })}
              className={FIELD}
            />
          </label>
          <Placeholders
            paths={paths}
            format={(p) => `{{${p}}}`}
            fieldLabel={label("start data field", "Startdaten-Feld")}
            insertLabel={t("Insert", "Einfügen")}
            onInsert={insertText}
          />
          <p className="text-[11px] text-muted-foreground">
            {t(
              "If nobody decides in time, the approval counts as rejected.",
              "Entscheidet niemand rechtzeitig, gilt die Freigabe als abgelehnt.",
            )}
          </p>
        </>
      )}

      <div className="grid gap-1.5">
        <label className="grid gap-1.5">
          <span>{t("Condition (optional)", "Bedingung (optional)")}</span>
          <input
            ref={conditionRef}
            aria-label={label("condition", "Bedingung")}
            value={stage.condition}
            placeholder="$.budget_eur > 1000"
            onChange={(e) => onChange({ ...stage, condition: e.target.value })}
            className={`${FIELD} font-mono text-xs`}
          />
        </label>
        <Placeholders
          paths={conditionPaths}
          format={(p) => `$.${p}`}
          fieldLabel={label("condition start data field", "Bedingung Startdaten-Feld")}
          insertLabel={t("Insert into condition", "In Bedingung einfügen")}
          onInsert={insertCondition}
        />
        <span className="text-[11px] text-muted-foreground">
          {t(
            "When it is false the stage is skipped, and so is what waits only for it.",
            "Ist sie falsch, wird die Stufe übersprungen und mit ihr, was nur auf sie wartet.",
          )}
        </span>
      </div>

      {outcomes.length > 0 && (
        <div className="grid gap-1.5">
          <span>{t("Starts after", "Startet nach")}</span>
          <div className="flex flex-wrap gap-x-3 gap-y-1">
            {outcomes.map((o) => (
              <label key={o} className="inline-flex items-center gap-1.5 font-mono text-xs">
                <input
                  type="checkbox"
                  aria-label={o}
                  checked={stage.after.includes(o)}
                  onChange={(e) =>
                    onChange({
                      ...stage,
                      after: e.target.checked
                        ? [...stage.after, o]
                        : stage.after.filter((x) => x !== o),
                    })
                  }
                />
                {o}
              </label>
            ))}
          </div>
          <div className="flex gap-3 text-xs" role="radiogroup">
            {([false, true] as const).map((all) => (
              <label key={String(all)} className="inline-flex items-center gap-1.5">
                <input
                  type="radio"
                  name={`stage-${n}-join`}
                  checked={stage.joinAll === all}
                  onChange={() => onChange({ ...stage, joinAll: all })}
                />
                {all ? t("All of them", "Alle davon") : t("Any of them", "Eines davon")}
              </label>
            ))}
          </div>
          <span className="text-[11px] text-muted-foreground">
            {t(
              "Nothing ticked: the stage starts with the run.",
              "Nichts angehakt: Die Stufe startet mit dem Run.",
            )}
          </span>
        </div>
      )}

      <RepeatInputs
        label={label}
        stage={stage}
        backTo={repeatBackToOptions(stages, index)}
        problems={repeatRuleProblems(stages, index, t)}
        onChange={(repeat) =>
          onChange({
            ...stage,
            repeat: repeat === true ? newRepeatDraft(stages, index) : repeat,
          })
        }
      />
    </fieldset>
  );
}

/** A stage's optional repeat: back to a stage it waits for (directly or
 *  through others), on one of its outcomes, 1 to 5 times. Offered once
 *  something runs before the stage; kept in view while a rule is set, so
 *  a rule gone stale can be fixed or turned off. `onChange(true)` turns it
 *  on with defaults. */
function RepeatInputs({
  label,
  stage,
  backTo,
  problems,
  onChange,
}: {
  label: Tr;
  stage: StageDraft;
  backTo: string[];
  problems: string[];
  onChange: (repeat: RepeatDraft | null | true) => void;
}) {
  const t = useT();
  const rule = stage.repeat;
  if (backTo.length === 0 && !rule) return null;
  const set = (over: Partial<RepeatDraft>) => rule && onChange({ ...rule, ...over });
  return (
    <div className="grid gap-1.5">
      <label className="inline-flex items-center gap-1.5">
        <input
          type="checkbox"
          aria-label={label("go back", "zurück")}
          checked={rule !== null}
          onChange={(e) => onChange(e.target.checked ? true : null)}
        />
        <span>{t("Go back on…", "Zurück bei…")}</span>
      </label>
      {rule && (
        <>
          <div className="grid gap-3 sm:grid-cols-3">
            <label className="grid gap-1.5">
              <span>{t("Outcome", "Ergebnis")}</span>
              <select
                aria-label={label("go back when", "zurück bei")}
                value={rule.when}
                onChange={(e) => set({ when: e.target.value })}
                className={`${FIELD} font-mono text-xs`}
              >
                {repeatWhenOptions(stage.kind).map((o) => (
                  <option key={o} value={o}>
                    {o}
                  </option>
                ))}
              </select>
            </label>
            <label className="grid gap-1.5">
              <span>{t("Back to", "Zurück zu")}</span>
              <select
                aria-label={label("go back to", "zurück zu")}
                value={rule.backTo}
                onChange={(e) => set({ backTo: e.target.value })}
                className={`${FIELD} font-mono text-xs`}
              >
                {!backTo.includes(rule.backTo) && (
                  // A stage since renamed, removed or no longer waited for.
                  <option value={rule.backTo} disabled>
                    {rule.backTo || t("Select…", "Auswählen…")}
                  </option>
                )}
                {backTo.map((id) => (
                  <option key={id} value={id}>
                    {id}
                  </option>
                ))}
              </select>
            </label>
            <label className="grid gap-1.5">
              <span>{t("At most (times)", "Höchstens (mal)")}</span>
              <input
                type="number"
                aria-label={label("go back at most (times)", "höchstens zurück (mal)")}
                min={MIN_REPEAT_MAX}
                max={MAX_REPEAT_MAX}
                value={rule.max}
                onChange={(e) => set({ max: Number(e.target.value) })}
                className={FIELD}
              />
            </label>
          </div>
          {problems.map((p) => (
            <p key={p} className="text-[11px] text-[color:var(--status-error)]">
              {p.charAt(0).toUpperCase() + p.slice(1)}
            </p>
          ))}
          <span className="text-[11px] text-muted-foreground">
            {t(
              "The stage it goes back to and everything after it run again as a new round; after the last round the outcome counts as usual. Inside that round {{repeat.reason}}, {{repeat.round}} and {{repeat.previous}} say why, which round, and what the stage handed back last time.",
              "Die Stufe, zu der es zurückgeht, und alles danach laufen als neue Runde erneut; nach der letzten Runde gilt das Ergebnis wie sonst. In dieser Runde sagen {{repeat.reason}}, {{repeat.round}} und {{repeat.previous}}, warum, welche Runde und was die Stufe beim letzten Mal zurückgegeben hat.",
            )}
          </span>
        </>
      )}
    </div>
  );
}

/** Clickable placeholders: an earlier agent stage's result fields, and any
 *  key of the start data typed in by name. `format` writes a path the way
 *  its target reads it: `{{path}}` in text, `$.path` in a condition. */
function Placeholders({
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

/** An agent or for-each stage's retries and time limit: per attempt, or per
 *  item. An empty time limit means none. */
function RetryInputs({
  label,
  per,
  value,
  onChange,
}: {
  label: Tr;
  per: "attempt" | "item";
  value: RetryDraft;
  onChange: (over: Partial<RetryDraft>) => void;
}) {
  const t = useT();
  return (
    <div className="grid gap-1.5">
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1.5">
          <span>{t("Retries", "Wiederholungen")}</span>
          <input
            type="number"
            aria-label={label("retries", "Wiederholungen")}
            min={0}
            max={MAX_RETRIES}
            value={value.retries}
            onChange={(e) => onChange({ retries: Number(e.target.value) })}
            className={FIELD}
          />
        </label>
        <label className="grid gap-1.5">
          <span>{t("Time limit (minutes)", "Zeitlimit (Minuten)")}</span>
          <input
            type="number"
            aria-label={label("time limit (minutes)", "Zeitlimit (Minuten)")}
            min={MIN_TIMEOUT_MINUTES}
            max={MAX_TIMEOUT_MINUTES}
            value={value.timeoutMinutes}
            placeholder={t("none", "keins")}
            onChange={(e) => onChange({ timeoutMinutes: e.target.value })}
            className={FIELD}
          />
        </label>
      </div>
      <span className="text-[11px] text-muted-foreground">
        {per === "attempt"
          ? t(
              "A failed attempt (no result, an error, past its time limit) starts again up to 3 times; the time limit counts per attempt, only while the run is working.",
              "Ein fehlgeschlagener Versuch (kein Ergebnis, ein Fehler, über dem Zeitlimit) startet bis zu 3-mal neu; das Zeitlimit gilt pro Versuch und zählt nur, solange der Lauf arbeitet.",
            )
          : t(
              "A failed item starts again up to 3 times; the time limit counts per item, only while its run is working.",
              "Ein fehlgeschlagener Eintrag startet bis zu 3-mal neu; das Zeitlimit gilt pro Eintrag und zählt nur, solange sein Lauf arbeitet.",
            )}
      </span>
    </div>
  );
}

/** How long the agent search waits for typing to settle before asking. */
const SEARCH_DEBOUNCE_MS = 250;

/** An agent stage's agent: a search box over the server's list of the agents
 *  this person may start (the first page by name), and the choice. The
 *  chosen agent stays listed by name while a search no longer finds it. */
function AgentPicker({
  label,
  agentId,
  agentName,
  onChange,
}: {
  label: Tr;
  agentId: string;
  agentName: string;
  onChange: (agentId: string, name: string) => void;
}) {
  const t = useT();
  const [search, setSearch] = useState("");
  const startable = useFlowStartableAgents(useDebouncedValue(search, SEARCH_DEBOUNCE_MS), true);
  const options =
    agentId && !startable.agents.some((a) => a.id === agentId)
      ? [{ id: agentId, name: agentName || agentId }, ...startable.agents]
      : startable.agents;
  return (
    <div className="grid gap-1.5">
      <input
        type="search"
        aria-label={label("agent search", "Agentensuche")}
        value={search}
        onChange={(e) => setSearch(e.target.value)}
        placeholder={t("Search agents", "Agenten suchen")}
        className={FIELD}
      />
      <select
        aria-label={label("agent", "Agent")}
        value={agentId}
        onChange={(e) =>
          onChange(e.target.value, options.find((a) => a.id === e.target.value)?.name ?? "")
        }
        className={FIELD}
      >
        <option value="">
          {startable.isLoading ? t("Loading…", "Lädt…") : t("Select…", "Auswählen…")}
        </option>
        {options.map((a) => (
          <option key={a.id} value={a.id}>
            {a.name}
          </option>
        ))}
      </select>
    </div>
  );
}
