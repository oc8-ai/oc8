// The selected stage's fields, beside the canvas, in four sections: who does
// the work (a department, or an agent), the task (what it is told, from the
// data it may read, and what it waits for), the result, and the rest under
// "Advanced" (retries, time limit, condition, repeat, the stage id, tokens).
// A stage hands work to a department, runs an agent (once, or once per item
// of a list), or asks a department yes or no. Each field shows its own
// problems; the title and the kind sit in the inspector's header.

import { useMemo, useRef, useState } from "react";

import {
  buildFlowSpec,
  DEFAULT_TOKENS_PER_ITEM,
  displayName,
  MAX_EXPIRY_HOURS,
  MAX_TOKENS_PER_ITEM,
  MIN_EXPIRY_HOURS,
  MIN_TOKENS_PER_ITEM,
  listSources,
  newRepeatDraft,
  outcomeOptions,
  repeatBackToOptions,
  runsBefore,
  type FlowProblem,
  type StageDraft,
} from "@/components/flows/flow-draft";
import { refusalMessage, type RenameRefusal } from "@/components/flows/flow-graph";
import { AgentPicker } from "@/components/flows/inspector/agent-picker";
import { AvailableData } from "@/components/flows/inspector/available-data";
import { availableData } from "@/components/flows/inspector/data-groups";
import { ConditionBuilder } from "@/components/flows/inspector/condition-builder";
import {
  DepartmentCards,
  FIELD,
  HandoffTypeSelect,
  type Option,
} from "@/components/flows/inspector/fields";
import { PayloadMapEditor } from "@/components/flows/inspector/payload-map-editor";
import { RepeatInputs } from "@/components/flows/inspector/repeat-inputs";
import { RetryInputs } from "@/components/flows/inspector/retry-inputs";
import { Field, FieldProblems, InspectorSection } from "@/components/flows/inspector/section";
import { ResultFieldsEditor } from "@/components/result-fields-editor";
import { startDataKeys } from "@/lib/flows";
import { useT } from "@/lib/i18n";

const NO_TRIGGER_DATA = { fields: [] as string[], eventPaths: [] as string[] };

/** The items picker's choice for "a start data field". */
const FROM_START = "__start__";

/** The fields under "Advanced", whose problems its heading counts. */
const ADVANCED = new Set(["retries", "timeout", "maxTokens", "condition", "repeat", "id"]);

/** `onChange` takes the stage as edited; `onRename` gives it a new id (and
 *  every reference to it the same), or says why not. `problems` are the
 *  stage's own (`flowProblemList`), each shown at its field. */
export function StageInspector({
  stage,
  index,
  stages,
  departments,
  handoffTypes = null,
  problems = [],
  published = false,
  triggerData = NO_TRIGGER_DATA,
  onChange,
  onRename,
}: {
  stage: StageDraft;
  index: number;
  stages: StageDraft[];
  departments: Option[];
  /** The registered handoff types' names; null while not loaded (or not
   *  readable), when the type is typed in. */
  handoffTypes?: string[] | null;
  problems?: FlowProblem[];
  /** Whether the flow's current version has this stage (by id): its id then
   *  stays when the title changes. */
  published?: boolean;
  /** What the flow's triggers set (`triggerStartData`): start fields, and
   *  the event paths they read, offered with the rest. */
  triggerData?: { fields: string[]; eventPaths: string[] };
  onChange: (next: StageDraft) => void;
  onRename: (id: string) => RenameRefusal | null;
}) {
  const t = useT();
  const set = <K extends "handoff" | "agent" | "forEach" | "approval">(
    key: K,
    over: Partial<StageDraft[K]>,
  ) => onChange({ ...stage, [key]: { ...stage[key], ...over } });
  const of = (key: string) => problems.filter((p) => p.fieldKey === key);

  // Where a placeholder goes: an agent's or a for-each stage's instruction,
  // or an approval's title or detail (whichever had the focus last).
  const instructionRef = useRef<HTMLTextAreaElement>(null);
  const titleRef = useRef<HTMLInputElement>(null);
  const detailRef = useRef<HTMLTextAreaElement>(null);
  const [approvalTarget, setApprovalTarget] = useState<"title" | "detail">("detail");
  type Target = "instruction" | "title" | "detail";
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

  // The start data fields the flow reads so far, offered with the results.
  const startKeys = useMemo(
    () => [
      ...new Set([
        ...startDataKeys(
          buildFlowSpec({ id: "", event: "", fromDepartmentId: "", stages }, "0.0.0"),
        ),
        ...triggerData.fields,
      ]),
    ],
    [stages, triggerData.fields],
  );
  // The event is there to read only when a trigger may start the flow.
  const eventPaths = triggerData === NO_TRIGGER_DATA ? undefined : triggerData.eventPaths;
  const textData = availableData(stages, index, t, { startKeys, eventPaths });
  const conditionData = availableData(stages, index, t, {
    condition: true,
    startKeys,
    eventPaths,
  });
  // A payload is read when the handoff fires: only what has ended by then
  // (`runsBefore`), not every earlier stage.
  const upstream = runsBefore(stages, index);
  const payloadData = textData.filter(
    (g) => g.key === "start" || (g.key.startsWith("stage:") && upstream.has(g.key.slice(6))),
  );
  const startField = t("Start data field", "Startdaten-Feld");
  const insert = t("Insert", "Einfügen");
  const available = (
    <AvailableData
      groups={textData}
      format={(p) => `{{${p}}}`}
      onInsert={insertText}
      fieldLabel={startField}
      insertLabel={insert}
    />
  );
  const sources = listSources(stages, index);
  const outcomes = outcomeOptions(stages, index);
  const loose = problems.filter((p) => !p.fieldKey || p.fieldKey === "title");
  const advancedCount = problems.filter((p) => p.fieldKey && ADVANCED.has(p.fieldKey)).length;

  const agentPicker = (body: "agent" | "forEach") => (
    <Field
      fieldKey="agent"
      label={t("Agent", "Agent")}
      hint={
        body === "agent"
          ? t("Published agents you may start", "Veröffentlichte Agenten, die du starten darfst")
          : t(
              "Runs once per item, one at a time",
              "Läuft einmal pro Eintrag, einer nach dem anderen",
            )
      }
      info={
        body === "agent"
          ? t(
              "Only published agents on a built-in runtime that you may start. The first 50 by name; type to search.",
              "Nur veröffentlichte Agenten mit eingebauter Laufzeit, die du starten darfst. Die ersten 50 nach Name; tippe, um zu suchen.",
            )
          : t(
              "Runs once per item, one item at a time. Only published agents on a built-in runtime that you may start.",
              "Läuft einmal pro Eintrag, einer nach dem anderen. Nur veröffentlichte Agenten mit eingebauter Laufzeit, die du starten darfst.",
            )
      }
      problems={of("agent")}
    >
      <AgentPicker
        agentId={stage[body].agentId}
        agentName={stage[body].name}
        departments={departments}
        onChange={(agentId, name) => set(body, { agentId, name })}
      />
    </Field>
  );

  const startsAfter = outcomes.length > 0 && (
    <Field
      fieldKey="after"
      label={t("Starts after", "Startet nach")}
      hint={t(
        "Nothing ticked: the stage starts with the run.",
        "Nichts angehakt: Die Stufe startet mit dem Run.",
      )}
      problems={of("after")}
    >
      <div className="flex flex-wrap gap-x-3 gap-y-1">
        {outcomes.map((o) => (
          <label
            key={o}
            className="inline-flex min-w-0 max-w-full items-start gap-1.5 font-mono text-xs"
          >
            <input
              type="checkbox"
              className="mt-0.5 shrink-0"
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
            <span className="min-w-0 break-all">{o}</span>
          </label>
        ))}
      </div>
      <div className="flex gap-3 text-xs" role="radiogroup">
        {([false, true] as const).map((all) => (
          <label key={String(all)} className="inline-flex items-center gap-1.5">
            <input
              type="radio"
              name={`stage-${stage.key}-join`}
              checked={stage.joinAll === all}
              onChange={() => onChange({ ...stage, joinAll: all })}
            />
            {all ? t("All of them", "Alle davon") : t("Any of them", "Eines davon")}
          </label>
        ))}
      </div>
    </Field>
  );

  const resultFields = (body: "agent" | "forEach") => (
    <Field
      fieldKey="fields"
      label={t("Result fields", "Ergebnisfelder")}
      hint={t("1 to 10; later stages can read them", "1 bis 10; spätere Stufen können sie lesen")}
      info={
        body === "agent"
          ? t(
              "What the agent hands back: 1 to 10 result fields. Later stages can read them.",
              "Was der Agent zurückgibt: 1 bis 10 Ergebnisfelder. Spätere Stufen können sie lesen.",
            )
          : t(
              "What the agent hands back per item: 1 to 10 result fields, the columns of the stage's table. Later stages read the table and its done, failed and total counts.",
              "Was der Agent pro Eintrag zurückgibt: 1 bis 10 Ergebnisfelder, die Spalten der Tabelle der Stufe. Spätere Stufen lesen die Tabelle und ihre Zahlen done, failed und total.",
            )
      }
      problems={of("fields")}
    >
      <ResultFieldsEditor
        noun="field"
        allowList={body === "agent"}
        value={stage[body].fields}
        onChange={(fields) => set(body, { fields })}
      />
    </Field>
  );

  return (
    <div data-testid="stage-inspector" className="grid gap-3 text-sm">
      {loose.length > 0 && (
        <div className="rounded-md border border-[color:var(--status-error)]/40 px-2 py-1.5">
          <FieldProblems problems={loose} />
        </div>
      )}

      <InspectorSection name="who" title={t("Who", "Wer")}>
        {stage.kind === "handoff" && (
          <>
            <Field
              fieldKey="toDepartment"
              label={t("To department", "An Abteilung")}
              problems={of("toDepartment")}
            >
              <DepartmentCards
                label={t("To department", "An Abteilung")}
                value={stage.handoff.toDepartmentId}
                onChange={(id) => set("handoff", { toDepartmentId: id })}
                departments={departments}
              />
            </Field>
            <Field
              fieldKey="handoffType"
              label={t("Handoff type", "Übergabetyp")}
              problems={of("handoffType")}
            >
              {handoffTypes ? (
                <HandoffTypeSelect
                  label={t("Handoff type", "Übergabetyp")}
                  value={stage.handoff.type}
                  onChange={(type) => set("handoff", { type })}
                  types={handoffTypes}
                />
              ) : (
                <input
                  aria-label={t("Handoff type", "Übergabetyp")}
                  value={stage.handoff.type}
                  onChange={(e) => set("handoff", { type: e.target.value })}
                  className={FIELD}
                />
              )}
            </Field>
            <Field fieldKey="gate" label={t("Gate", "Gate")}>
              <select
                aria-label={t("Gate", "Gate")}
                value={stage.handoff.gate}
                onChange={(e) => set("handoff", { gate: e.target.value })}
                className={FIELD}
              >
                <option value="auto">{t("Automatic", "Automatisch")}</option>
                <option value="approval">{t("Requires approval", "Erfordert Freigabe")}</option>
              </select>
            </Field>
          </>
        )}
        {stage.kind === "agent" && agentPicker("agent")}
        {stage.kind === "for_each" && agentPicker("forEach")}
        {stage.kind === "approval" && (
          <Field
            fieldKey="department"
            label={t("Department that decides", "Entscheidende Abteilung")}
            problems={of("department")}
          >
            <DepartmentCards
              label={t("Department", "Abteilung")}
              value={stage.approval.departmentId}
              onChange={(id) => set("approval", { departmentId: id })}
              departments={departments}
            />
          </Field>
        )}
      </InspectorSection>

      <InspectorSection name="task" title={t("Task", "Aufgabe")}>
        {stage.kind === "handoff" && (
          <Field fieldKey="payload" problems={of("payload")}>
            <PayloadMapEditor
              value={stage.handoff.payloadMap}
              onChange={(payloadMap) => set("handoff", { payloadMap })}
              groups={payloadData}
            />
          </Field>
        )}
        {stage.kind === "agent" && (
          <Field
            fieldKey="instruction"
            label={t("Instruction", "Anweisung")}
            problems={of("instruction")}
          >
            <textarea
              ref={instructionRef}
              aria-label={t("Instruction", "Anweisung")}
              rows={5}
              value={stage.agent.instruction}
              placeholder={t(
                "Rate the lead {{company}} for a budget of {{budget_eur}} EUR.",
                "Bewerte den Lead {{company}} für ein Budget von {{budget_eur}} EUR.",
              )}
              onChange={(e) => set("agent", { instruction: e.target.value })}
              className={FIELD}
            />
            {available}
          </Field>
        )}
        {stage.kind === "for_each" && (
          <>
            <Field
              fieldKey="items"
              label={t("Items", "Einträge")}
              hint={
                stage.forEach.itemsFromStart
                  ? t("A JSON list in the start data", "Eine JSON-Liste in den Startdaten")
                  : t(
                      "A list result of an earlier agent stage",
                      "Ein Listen-Ergebnis einer früheren Agenten-Stufe",
                    )
              }
              info={
                stage.forEach.itemsFromStart
                  ? t(
                      'The start value is a JSON list: ["a", "b"] or [{"name": "a"}]. 1 to 1000 items.',
                      'Der Startwert ist eine JSON-Liste: ["a", "b"] oder [{"name": "a"}]. 1 bis 1000 Einträge.',
                    )
                  : t(
                      "A list result field of an earlier agent stage; let this stage wait for it.",
                      "Ein Listen-Ergebnisfeld einer früheren Agenten-Stufe; lass diese Stufe darauf warten.",
                    )
              }
              problems={of("items")}
            >
              <select
                aria-label={t("Items", "Einträge")}
                value={stage.forEach.itemsFromStart ? FROM_START : stage.forEach.items}
                onChange={(e) =>
                  set(
                    "forEach",
                    e.target.value === FROM_START
                      ? { itemsFromStart: true, items: "" }
                      : { itemsFromStart: false, items: e.target.value },
                  )
                }
                className={`${FIELD} text-xs`}
              >
                <option value="">{t("Select…", "Auswählen…")}</option>
                {sources.map((src) => {
                  const from = stages.find((s) => s.id === src.stageId);
                  const field = src.path.split(".").pop();
                  return (
                    <option key={src.path} value={src.path}>
                      {`${from ? displayName(from) : src.stageId} › ${field}`}
                    </option>
                  );
                })}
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
                <option value={FROM_START}>
                  {t("A start data field…", "Ein Startdaten-Feld…")}
                </option>
              </select>
              {stage.forEach.itemsFromStart && (
                <input
                  aria-label={t("Items start data field", "Einträge Startdaten-Feld")}
                  value={stage.forEach.items}
                  placeholder={t("e.g. lines", "z. B. positionen")}
                  onChange={(e) => set("forEach", { items: e.target.value })}
                  className={`${FIELD} font-mono text-xs`}
                />
              )}
            </Field>
            <Field
              fieldKey="instruction"
              label={t("Instruction per item", "Anweisung pro Eintrag")}
              problems={of("instruction")}
            >
              <textarea
                ref={instructionRef}
                aria-label={t("Instruction", "Anweisung")}
                rows={5}
                value={stage.forEach.instruction}
                placeholder={t(
                  "Find a price for {{item.article}}.",
                  "Finde einen Preis für {{item.article}}.",
                )}
                onChange={(e) => set("forEach", { instruction: e.target.value })}
                className={FIELD}
              />
              {available}
            </Field>
          </>
        )}
        {stage.kind === "approval" && (
          <>
            <Field
              fieldKey="approvalTitle"
              label={t("Title", "Titel")}
              problems={of("approvalTitle")}
            >
              <input
                ref={titleRef}
                aria-label={t("Title", "Titel")}
                onFocus={() => setApprovalTarget("title")}
                value={stage.approval.title}
                onChange={(e) => set("approval", { title: e.target.value })}
                className={FIELD}
              />
            </Field>
            <Field
              fieldKey="approvalDetail"
              label={t("Detail", "Details")}
              problems={of("approvalDetail")}
            >
              <textarea
                ref={detailRef}
                aria-label={t("Detail", "Details")}
                onFocus={() => setApprovalTarget("detail")}
                rows={3}
                value={stage.approval.detail}
                onChange={(e) => set("approval", { detail: e.target.value })}
                className={FIELD}
              />
            </Field>
            {available}
          </>
        )}
        {startsAfter}
      </InspectorSection>

      {stage.kind === "agent" && (
        <InspectorSection name="result" title={t("Result", "Ergebnis")}>
          {resultFields("agent")}
        </InspectorSection>
      )}
      {stage.kind === "for_each" && (
        <InspectorSection name="result" title={t("Result", "Ergebnis")}>
          {resultFields("forEach")}
        </InspectorSection>
      )}
      {stage.kind === "approval" && (
        <InspectorSection name="result" title={t("Result", "Ergebnis")}>
          <Field
            fieldKey="expires"
            label={t("Expires after (hours)", "Läuft ab nach (Stunden)")}
            hint={t(
              "If nobody decides in time, the approval counts as rejected.",
              "Entscheidet niemand rechtzeitig, gilt die Freigabe als abgelehnt.",
            )}
            problems={of("expires")}
          >
            <input
              type="number"
              aria-label={t("Expires after (hours)", "Läuft ab nach (Stunden)")}
              min={MIN_EXPIRY_HOURS}
              max={MAX_EXPIRY_HOURS}
              value={stage.approval.expiresAfterHours}
              onChange={(e) => set("approval", { expiresAfterHours: Number(e.target.value) })}
              className={FIELD}
            />
          </Field>
        </InspectorSection>
      )}

      <InspectorSection
        name="advanced"
        title={t("Advanced", "Erweitert")}
        defaultOpen={false}
        problemCount={advancedCount}
      >
        {stage.kind === "agent" && (
          <RetryInputs
            per="attempt"
            value={stage.agent}
            problems={problems}
            onChange={(over) => set("agent", over)}
          />
        )}
        {stage.kind === "for_each" && (
          <>
            <RetryInputs
              per="item"
              value={stage.forEach}
              problems={problems}
              onChange={(over) => set("forEach", over)}
            />
            <Field
              fieldKey="maxTokens"
              label={t("Max tokens per item", "Höchstens Tokens pro Eintrag")}
              hint={t("On average; empty for 400,000", "Im Schnitt; leer für 400.000")}
              info={t(
                "The stage stops once its items used this many tokens each on average (default 400,000, from 10,000 to 2,000,000); the item running then may go over.",
                "Die Stufe stoppt, sobald ihre Einträge im Schnitt so viele Tokens verbraucht haben (Standard 400.000, von 10.000 bis 2.000.000); der gerade laufende Eintrag kann darüber gehen.",
              )}
              problems={of("maxTokens")}
            >
              <input
                type="number"
                aria-label={t("Max tokens per item", "Höchstens Tokens pro Eintrag")}
                min={MIN_TOKENS_PER_ITEM}
                max={MAX_TOKENS_PER_ITEM}
                step={10_000}
                value={stage.forEach.maxTokensPerItem}
                placeholder={String(DEFAULT_TOKENS_PER_ITEM)}
                onChange={(e) => set("forEach", { maxTokensPerItem: e.target.value })}
                className={FIELD}
              />
            </Field>
          </>
        )}
        <Field
          fieldKey="condition"
          label={t("Condition", "Bedingung")}
          hint={t(
            "When it is false the stage is skipped",
            "Ist sie falsch, wird die Stufe übersprungen",
          )}
          info={t(
            "When it is false the stage is skipped, and so is what waits only for it.",
            "Ist sie falsch, wird die Stufe übersprungen und mit ihr, was nur auf sie wartet.",
          )}
          problems={of("condition")}
        >
          <ConditionBuilder
            condition={stage.condition}
            groups={conditionData}
            onChange={(condition) => onChange({ ...stage, condition })}
          />
        </Field>
        <Field fieldKey="repeat" problems={[]}>
          <RepeatInputs
            stage={stage}
            backTo={repeatBackToOptions(stages, index)}
            problems={of("repeat").map((p) => p.inline ?? p.message)}
            onChange={(repeat) =>
              onChange({
                ...stage,
                repeat: repeat === true ? newRepeatDraft(stages, index) : repeat,
              })
            }
          />
        </Field>
        <Field
          fieldKey="id"
          label={t("Stage id", "Stufen-ID")}
          hint={
            published
              ? t(
                  "Published: it stays when the title changes",
                  "Veröffentlicht: Sie bleibt, wenn sich der Titel ändert",
                )
              : t(
                  "Follows the title until you change it here",
                  "Folgt dem Titel, bis du sie hier änderst",
                )
          }
          problems={of("id")}
        >
          <StageIdInput stage={stage} onRename={onRename} />
        </Field>
      </InspectorSection>
    </div>
  );
}

/** The stage's id, typed freely and taken on leaving the field (or Enter):
 *  one rename, one undo step. An id another stage has is refused there and
 *  then, and the field goes back to the stage's id when left. */
function StageIdInput({
  stage,
  onRename,
}: {
  stage: StageDraft;
  onRename: (id: string) => RenameRefusal | null;
}) {
  const t = useT();
  const [typed, setTyped] = useState<string | null>(null);
  const [refusal, setRefusal] = useState<RenameRefusal | null>(null);
  const value = typed ?? stage.id;
  const commit = () => {
    if (typed === null) return;
    setTyped(null);
    if (typed === stage.id) return;
    setRefusal(onRename(typed));
  };
  return (
    <>
      <input
        aria-label={t("Stage id", "Stufen-ID")}
        aria-invalid={refusal !== null}
        // Escape here undoes the typing only: not the drawer's, nor the
        // editor's (which would let go of the stage).
        data-own-escape=""
        value={value}
        onChange={(e) => {
          setTyped(e.target.value);
          setRefusal(null);
        }}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            commit();
          } else if (e.key === "Escape") {
            e.stopPropagation();
            setTyped(null);
            setRefusal(null);
          }
        }}
        className={`${FIELD} font-mono text-xs`}
      />
      {refusal && (
        <span role="alert" className="text-[11px] text-[color:var(--status-error)]">
          {refusalMessage(refusal, t)}
        </span>
      )}
    </>
  );
}
