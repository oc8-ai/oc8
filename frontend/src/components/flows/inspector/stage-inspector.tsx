// The selected stage's fields, beside the canvas. A stage hands work to a
// department, runs an agent (once, or once per item of a list), or asks a
// department yes or no; it may wait for earlier stages' outcomes and read an
// earlier agent stage's result in its text.

import { useRef, useState } from "react";

import {
  DEFAULT_TOKENS_PER_ITEM,
  MAX_EXPIRY_HOURS,
  MAX_TOKENS_PER_ITEM,
  MIN_EXPIRY_HOURS,
  MIN_TOKENS_PER_ITEM,
  inRoundSet,
  itemPlaceholders,
  kindLabel,
  listSources,
  newRepeatDraft,
  outcomeOptions,
  REPEAT_PLACEHOLDERS,
  repeatBackToOptions,
  repeatRuleProblems,
  resultPlaceholders,
  type StageDraft,
} from "@/components/flows/flow-draft";
import { refusalMessage, type RenameRefusal } from "@/components/flows/flow-graph";
import { AgentPicker } from "@/components/flows/inspector/agent-picker";
import {
  DepartmentSelect,
  FIELD,
  HandoffTypeSelect,
  HINT,
  type Option,
} from "@/components/flows/inspector/fields";
import { PayloadMapEditor } from "@/components/flows/inspector/payload-map-editor";
import { Placeholders } from "@/components/flows/inspector/placeholders";
import { RepeatInputs } from "@/components/flows/inspector/repeat-inputs";
import { RetryInputs } from "@/components/flows/inspector/retry-inputs";
import { ResultFieldsEditor } from "@/components/result-fields-editor";
import type { FlowStageKind } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** The items picker's choice for "a start data field". */
const FROM_START = "__start__";

/** `onChange` takes the stage as edited; `onRename` gives it a new id (and
 *  every reference to it the same), or says why not. */
export function StageInspector({
  stage,
  index,
  stages,
  departments,
  handoffTypes = null,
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
  onChange: (next: StageDraft) => void;
  onRename: (id: string) => RenameRefusal | null;
}) {
  const t = useT();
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
  const startField = t("Start data field", "Startdaten-Feld");
  const insert = t("Insert", "Einfügen");

  return (
    <div data-testid="stage-inspector" className="grid gap-3 text-sm">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-1">
        <StageIdInput stage={stage} onRename={onRename} />
        <label className="grid gap-1.5">
          <span>{t("Kind", "Art")}</span>
          <select
            aria-label={t("Kind", "Art")}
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
      </div>

      {stage.kind === "handoff" && (
        <>
          <label className="grid gap-1.5">
            <span>{t("To department", "An Abteilung")}</span>
            <DepartmentSelect
              label={t("To department", "An Abteilung")}
              value={stage.handoff.toDepartmentId}
              onChange={(id) => set("handoff", { toDepartmentId: id })}
              departments={departments}
            />
          </label>
          <label className="grid gap-1.5">
            <span>{t("Handoff type", "Übergabetyp")}</span>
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
          </label>
          <label className="grid gap-1.5">
            <span>{t("Gate", "Gate")}</span>
            <select
              aria-label={t("Gate", "Gate")}
              value={stage.handoff.gate}
              onChange={(e) => set("handoff", { gate: e.target.value })}
              className={FIELD}
            >
              <option value="auto">{t("Automatic", "Automatisch")}</option>
              <option value="approval">{t("Requires approval", "Erfordert Freigabe")}</option>
            </select>
          </label>
          <PayloadMapEditor
            value={stage.handoff.payloadMap}
            onChange={(payloadMap) => set("handoff", { payloadMap })}
          />
        </>
      )}

      {stage.kind === "agent" && (
        <>
          <div className="grid gap-1.5">
            <span>{t("Agent", "Agent")}</span>
            <AgentPicker
              agentId={stage.agent.agentId}
              agentName={stage.agent.name}
              onChange={(agentId, name) => set("agent", { agentId, name })}
            />
            <span className={HINT}>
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
              aria-label={t("Instruction", "Anweisung")}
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
            fieldLabel={startField}
            insertLabel={insert}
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
          <RetryInputs per="attempt" value={stage.agent} onChange={(over) => set("agent", over)} />
        </>
      )}

      {stage.kind === "for_each" && (
        <>
          <div className="grid gap-1.5">
            <span>{t("Agent", "Agent")}</span>
            <AgentPicker
              agentId={stage.forEach.agentId}
              agentName={stage.forEach.name}
              onChange={(agentId, name) => set("forEach", { agentId, name })}
            />
            <span className={HINT}>
              {t(
                "Runs once per item, one item at a time. Only published agents on a built-in runtime that you may start.",
                "Läuft einmal pro Eintrag, einer nach dem anderen. Nur veröffentlichte Agenten mit eingebauter Laufzeit, die du starten darfst.",
              )}
            </span>
          </div>
          <div className="grid gap-1.5">
            <span>{t("Items", "Einträge")}</span>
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
                aria-label={t("Items start data field", "Einträge Startdaten-Feld")}
                value={stage.forEach.items}
                placeholder={t("e.g. lines", "z. B. positionen")}
                onChange={(e) => set("forEach", { items: e.target.value })}
                className={`${FIELD} font-mono text-xs`}
              />
            )}
            <span className={HINT}>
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
              aria-label={t("Instruction", "Anweisung")}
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
            fieldLabel={startField}
            insertLabel={insert}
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
          <RetryInputs per="item" value={stage.forEach} onChange={(over) => set("forEach", over)} />
          <label className="grid gap-1.5">
            <span>{t("Max tokens per item", "Höchstens Tokens pro Eintrag")}</span>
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
            <span className={HINT}>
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
          <label className="grid gap-1.5">
            <span>{t("Department that decides", "Entscheidende Abteilung")}</span>
            <DepartmentSelect
              label={t("Department", "Abteilung")}
              value={stage.approval.departmentId}
              onChange={(id) => set("approval", { departmentId: id })}
              departments={departments}
            />
          </label>
          <label className="grid gap-1.5">
            <span>{t("Expires after (hours)", "Läuft ab nach (Stunden)")}</span>
            <input
              type="number"
              aria-label={t("Expires after (hours)", "Läuft ab nach (Stunden)")}
              min={MIN_EXPIRY_HOURS}
              max={MAX_EXPIRY_HOURS}
              value={stage.approval.expiresAfterHours}
              onChange={(e) => set("approval", { expiresAfterHours: Number(e.target.value) })}
              className={FIELD}
            />
          </label>
          <label className="grid gap-1.5">
            <span>{t("Title", "Titel")}</span>
            <input
              ref={titleRef}
              aria-label={t("Title", "Titel")}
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
              aria-label={t("Detail", "Details")}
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
            fieldLabel={startField}
            insertLabel={insert}
            onInsert={insertText}
          />
          <p className={HINT}>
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
            aria-label={t("Condition", "Bedingung")}
            value={stage.condition}
            placeholder="$.budget_eur > 1000"
            onChange={(e) => onChange({ ...stage, condition: e.target.value })}
            className={`${FIELD} font-mono text-xs`}
          />
        </label>
        <Placeholders
          paths={conditionPaths}
          format={(p) => `$.${p}`}
          fieldLabel={t("Condition start data field", "Bedingung Startdaten-Feld")}
          insertLabel={t("Insert into condition", "In Bedingung einfügen")}
          onInsert={insertCondition}
        />
        <span className={HINT}>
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
                  name={`stage-${stage.key}-join`}
                  checked={stage.joinAll === all}
                  onChange={() => onChange({ ...stage, joinAll: all })}
                />
                {all ? t("All of them", "Alle davon") : t("Any of them", "Eines davon")}
              </label>
            ))}
          </div>
          <span className={HINT}>
            {t(
              "Nothing ticked: the stage starts with the run.",
              "Nichts angehakt: Die Stufe startet mit dem Run.",
            )}
          </span>
        </div>
      )}

      <RepeatInputs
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
    <label className="grid gap-1.5">
      <span>{t("Stage id", "Stufen-ID")}</span>
      <input
        aria-label={t("Stage id", "Stufen-ID")}
        aria-invalid={refusal !== null}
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
    </label>
  );
}
