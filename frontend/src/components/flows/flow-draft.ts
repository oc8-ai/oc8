// The create-flow form's model: the stages as typed, and how they become the
// spec v2 the server validates (backend collab/flow_spec.py). The server stays
// the authority; the checks here only keep the form from offering the
// impossible.

import {
  emptyResultField,
  resultFieldsValid,
  toResultFieldDrafts,
  toResultFields,
  type ResultFieldDraft,
} from "@/lib/result-fields";
import type { ResultColumn } from "@/lib/agent-batches";
import type { FlowStageKind } from "@/lib/hooks";

type Tr = (en: string, de: string) => string;

/** What a stage can end as, per kind (`OUTCOMES` in flow_spec.py). */
export const STAGE_OUTCOMES: Record<FlowStageKind, string[]> = {
  handoff: ["completed", "rejected", "skipped"],
  agent: ["completed", "failed", "skipped"],
  approval: ["approved", "rejected", "skipped"],
  for_each: ["completed", "failed", "skipped"],
};

export const STAGE_ID = /^[\w-]+$/;
export const MIN_EXPIRY_HOURS = 1;
export const MAX_EXPIRY_HOURS = 720;
export const DEFAULT_EXPIRY_HOURS = 72;
export const MAX_RETRIES = 3;
export const MIN_TIMEOUT_MINUTES = 1;
export const MAX_TIMEOUT_MINUTES = 1440;
/** Tokens one item of a for-each stage may spend (`max_tokens_per_item`):
 *  its batch's cap is this times the items. */
export const DEFAULT_TOKENS_PER_ITEM = 400_000;
export const MIN_TOKENS_PER_ITEM = 10_000;
export const MAX_TOKENS_PER_ITEM = 2_000_000;
/** What a for-each stage hands later stages (`FOR_EACH_RESULT`): its table
 *  and its counts; a condition compares the counts only (`FOR_EACH_COUNTS`). */
export const FOR_EACH_COUNTS = ["done", "failed", "total"];
export const FOR_EACH_RESULT = [...FOR_EACH_COUNTS, "rows"];
/** The batch column that holds each item's instruction: no result field of a
 *  for-each stage may take its name (`TASK_COLUMN`). */
export const TASK_COLUMN = "task";
/** The placeholder a for-each instruction reads the current item from. */
const ITEM_PATH = /^item(\.|$)/;
/** A start data key a for-each stage may run over: `[\w-]+` as Python's
 *  Unicode `\w` reads it. */
const START_KEY = /^[\p{L}\p{N}_-]+$/u;
const PLACEHOLDER = /\{\{\s*([^{}]+?)\s*\}\}/g;
/** How often a repeat may send the run back (`StageRepeat.max`). */
export const DEFAULT_REPEAT_MAX = 3;
export const MIN_REPEAT_MAX = 1;
export const MAX_REPEAT_MAX = 5;
/** What a stage inside a round set may read of its repeat (`REPEAT_FIELDS`). */
export const REPEAT_PLACEHOLDERS = ["repeat.reason", "repeat.round", "repeat.previous"];
const REPEAT_PATH = /^repeat(\.|$)/;

/** A stage's repeat rule: when it ends with `when`, the run goes back to
 *  `backTo` (an earlier stage it waits for), at most `max` times. */
export interface RepeatDraft {
  backTo: string;
  when: string;
  max: number;
  /** A loaded rule's fields the draft does not model. */
  extra?: Extra;
}

/** An agent or for-each stage's retries (0..3) and its time limit in minutes
 *  per attempt or item: the text as typed, empty for none. */
export interface RetryDraft {
  retries: number;
  timeoutMinutes: string;
}

/** A spec's fields the draft does not model, kept as loaded so publishing
 *  the draft again writes them back unchanged. */
export type Extra = Record<string, unknown>;

export interface StageDraft {
  /** The card's React key: stays put while the id is retyped or a card goes. */
  key: string;
  id: string;
  /** A readable name ("Anfrage prüfen"); empty for none, then the id shows. */
  title: string;
  kind: FlowStageKind;
  /** `<stage>.<outcome>` entries of earlier stages this one waits for. */
  after: string[];
  /** Wait for all of `after` (`after_all`) rather than any (`after`). */
  joinAll: boolean;
  /** Optional, e.g. `$.stages.rate.result.amount > 1000`; empty for none. */
  condition: string;
  // Every kind's body is kept, so switching the kind back loses nothing.
  /** `payloadMap`: target field -> source path (`payload_map`). */
  handoff: {
    type: string;
    toDepartmentId: string;
    gate: string;
    payloadMap: Record<string, string>;
    extra: Extra;
  };
  /** `name` is the chosen agent's, for the picker; only `agentId` is published. */
  agent: {
    agentId: string;
    name: string;
    instruction: string;
    fields: ResultFieldDraft[];
    extra: Extra;
  } & RetryDraft;
  /** `items` is an earlier list result (`stages.<id>.result.<field>`), or the
   *  start data key typed in when `itemsFromStart`. */
  forEach: {
    agentId: string;
    name: string;
    items: string;
    itemsFromStart: boolean;
    instruction: string;
    fields: ResultFieldDraft[];
    /** Tokens per item as typed; empty for the default. */
    maxTokensPerItem: string;
    extra: Extra;
  } & RetryDraft;
  approval: {
    departmentId: string;
    title: string;
    detail: string;
    expiresAfterHours: number;
    extra: Extra;
  };
  /** Optional: go back to an earlier stage on an outcome; null for none. */
  repeat: RepeatDraft | null;
  /** The stage's own fields the draft does not model (a loaded spec's). */
  extra: Extra;
}

let keys = 0;

export function newStageDraft(id: string): StageDraft {
  return blankStage(`stage-card-${++keys}`, id);
}

function blankStage(key: string, id: string): StageDraft {
  return {
    key,
    id,
    title: "",
    kind: "handoff",
    after: [],
    joinAll: false,
    condition: "",
    handoff: { type: "work_item", toDepartmentId: "", gate: "auto", payloadMap: {}, extra: {} },
    agent: {
      agentId: "",
      name: "",
      instruction: "",
      fields: [emptyResultField()],
      retries: 0,
      timeoutMinutes: "",
      extra: {},
    },
    forEach: {
      agentId: "",
      name: "",
      items: "",
      itemsFromStart: false,
      instruction: "",
      fields: [emptyResultField()],
      retries: 0,
      timeoutMinutes: "",
      maxTokensPerItem: "",
      extra: {},
    },
    approval: {
      departmentId: "",
      title: "",
      detail: "",
      expiresAfterHours: DEFAULT_EXPIRY_HOURS,
      extra: {},
    },
    repeat: null,
    extra: {},
  };
}

/** What the stage is called on screen: its title, or its id without one. */
export function displayName(stage: { id: string; title?: string | null }): string {
  return stage.title?.trim() || stage.id;
}

/** The longest title a stage may have (`StageTitle`). */
export const MAX_TITLE_LENGTH = 80;

const SPELLED_OUT: Record<string, string> = { ä: "ae", ö: "oe", ü: "ue", ß: "ss" };

/** The longest id `slugifyStageId` makes, collision suffix included. */
export const MAX_SLUG_LENGTH = 48;

/** `slug` cut to `max` characters, without a dash left at its end. */
const cutSlug = (slug: string, max: number) => slug.slice(0, max).replace(/-+$/, "");

/** A stage id made from `title` that none of `taken` uses: lowercase, umlauts
 *  spelled out, other accents dropped, anything outside `[a-z0-9_-]` a single dash, `-2`, `-3`, ...
 *  on a collision, and `stage` when nothing is left. It is at most
 *  `MAX_SLUG_LENGTH` long: a long title would only make a long id. */
export function slugifyStageId(title: string, taken: Iterable<string>): string {
  const slug = title
    .normalize("NFC")
    .toLowerCase()
    .replace(/[äöüß]/g, (c) => SPELLED_OUT[c])
    // Other accents go: "é" is "e" plus a combining mark.
    .normalize("NFD")
    .replace(/\p{M}/gu, "")
    .replace(/[^a-z0-9_-]/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "");
  const base = cutSlug(slug, MAX_SLUG_LENGTH) || "stage";
  const used = new Set(taken);
  if (!used.has(base)) return base;
  let n = 2;
  const numbered = () => `${cutSlug(base, MAX_SLUG_LENGTH - `-${n}`.length)}-${n}`;
  while (used.has(numbered())) n++;
  return numbered();
}

/** An id no stage uses yet. */
export function nextStageId(stages: StageDraft[]): string {
  const taken = new Set(stages.map((s) => s.id));
  let n = stages.length + 1;
  while (taken.has(`stage-${n}`)) n++;
  return `stage-${n}`;
}

/** Every outcome of the stages before `index` that it may wait for. */
export function outcomeOptions(stages: StageDraft[], index: number): string[] {
  return stages
    .slice(0, index)
    .filter((s) => STAGE_ID.test(s.id))
    .flatMap((s) => STAGE_OUTCOMES[s.kind].map((o) => `${s.id}.${o}`));
}

const usableName = (name: string) => name !== "" && !/[.{}]/.test(name);

/** Whether a condition can name `path`: the server splits a condition at
 *  whitespace, so a path with a space in it is no path there. */
export const conditionPath = (path: string) => !/\s/.test(path);

/** `stages.<id>.result.<field>` for every named result field of an agent
 *  stage before `index`, and a for-each stage's table and counts: what a
 *  template there may read. A condition compares scalars only: a for-each
 *  stage's counts, not its table, and no list result field; nor a field
 *  with whitespace in its name (`conditionPath`). */
export function resultPlaceholders(
  stages: StageDraft[],
  index: number,
  { condition = false }: { condition?: boolean } = {},
): string[] {
  return stages
    .slice(0, index)
    .filter((s) => STAGE_ID.test(s.id))
    .flatMap((s) => {
      const names =
        s.kind === "agent"
          ? toResultFields(s.agent.fields)
              .filter((f) => !(condition && f.type === "list"))
              .map((f) => f.name)
              .filter((name) => usableName(name) && (!condition || conditionPath(name)))
          : s.kind === "for_each"
            ? condition
              ? FOR_EACH_COUNTS
              : FOR_EACH_RESULT
            : [];
      return names.map((name) => `stages.${s.id}.result.${name}`);
    });
}

export interface ListSource {
  /** `stages.<id>.result.<field>`: what a for-each stage's `items` names. */
  path: string;
  stageId: string;
  itemFields: string[];
}

/** Every list result field of an agent stage before `index`: what a for-each
 *  stage there may run over (besides a start data key). */
export function listSources(stages: StageDraft[], index: number): ListSource[] {
  return stages
    .slice(0, index)
    .filter((s) => s.kind === "agent" && STAGE_ID.test(s.id))
    .flatMap((s) =>
      toResultFields(s.agent.fields)
        .filter((f) => f.type === "list" && usableName(f.name))
        .map((f) => ({
          path: `stages.${s.id}.result.${f.name}`,
          stageId: s.id,
          itemFields: (f.item_fields ?? []).map((g) => g.name).filter(usableName),
        })),
    );
}

/** The item fields a for-each stage's instruction may read: its source's,
 *  null for start data (no declared shape), undefined while no list is
 *  chosen. */
function itemFieldsOf(stages: StageDraft[], index: number): string[] | null | undefined {
  const fe = stages[index].forEach;
  if (fe.itemsFromStart) return null;
  return listSources(stages, index).find((s) => s.path === fe.items)?.itemFields;
}

/** `item.<field>` per item field of a for-each stage's source, `item` for
 *  start data (a list of texts), none while no source is chosen. */
export function itemPlaceholders(stages: StageDraft[], index: number): string[] {
  const fields = itemFieldsOf(stages, index);
  if (fields === undefined) return [];
  if (fields === null) return ["item"];
  return fields.map((f) => `item.${f}`);
}

/** The outcomes the stage at `index` waits for as it publishes: its ticked
 *  `after` entries still offered (an earlier stage's current id and kind),
 *  in option order. A tick left behind by a renamed, removed or re-kinded
 *  stage is dropped, here as in the spec, so every check reads the edges
 *  the server will see. */
export function publishedAfter(stages: StageDraft[], index: number): string[] {
  const ticked = stages[index].after;
  return outcomeOptions(stages, index).filter((o) => ticked.includes(o));
}

const refOf = (outcome: string) => outcome.slice(0, outcome.lastIndexOf("."));

/** The stages each stage waits for, as indexes, read by id and regardless
 *  of order: an `after` entry counts when a stage has that id and its kind
 *  has that outcome. The edges `publishedAfter` keeps once the stages are in
 *  topological order. */
export function stageEdges(stages: StageDraft[]): number[][] {
  const at = new Map<string, number>();
  stages.forEach((s, i) => {
    if (STAGE_ID.test(s.id) && !at.has(s.id)) at.set(s.id, i);
  });
  return stages.map((s, i) => {
    const from = new Set<number>();
    for (const entry of s.after) {
      const j = at.get(refOf(entry));
      const outcome = entry.slice(entry.lastIndexOf(".") + 1);
      if (j !== undefined && j !== i && STAGE_OUTCOMES[stages[j].kind].includes(outcome)) {
        from.add(j);
      }
    }
    return [...from];
  });
}

/** The stages in an order where each comes after every stage it waits for,
 *  otherwise as they were: a stage moves only when it must. A cycle (which
 *  the server refuses) keeps its stages in their old order, at the end. */
export function topoSort(stages: StageDraft[]): StageDraft[] {
  const edges = stageEdges(stages);
  const waiting = edges.map((from) => from.length);
  const next = stages.map(() => [] as number[]);
  edges.forEach((from, i) => from.forEach((j) => next[j].push(i)));
  const placed = new Set<number>();
  const order: number[] = [];
  for (;;) {
    // The first stage, in the old order, with nothing left to wait for.
    const i = waiting.findIndex((n, k) => n === 0 && !placed.has(k));
    if (i < 0) break;
    placed.add(i);
    order.push(i);
    for (const k of next[i]) waiting[k]--;
  }
  stages.forEach((_, i) => {
    if (!placed.has(i)) order.push(i);
  });
  return order.every((i, k) => i === k) ? stages : order.map((i) => stages[i]);
}

/** Every stage `index` waits for, theirs, and so on: what has ended before it
 *  fires (`_runs_before`), over the published edges. Stages are matched by
 *  id. */
export function runsBefore(stages: StageDraft[], index: number): Set<string> {
  const at = new Map(stages.map((s, i) => [s.id, i]));
  const seen = new Set<string>();
  const todo = publishedAfter(stages, index).map(refOf);
  while (todo.length > 0) {
    const id = todo.pop()!;
    if (seen.has(id)) continue;
    seen.add(id);
    const i = at.get(id);
    if (i !== undefined) todo.push(...publishedAfter(stages, i).map(refOf));
  }
  return seen;
}

/** A handoff's payload map: every field has a source, and a source reading a
 *  stage's result (`$.stages.<id>.…`) names a stage that has ended before
 *  this one fires, or the field would be empty when the work is handed off. */
function payloadMapProblems(stages: StageDraft[], index: number, at: Tr): Issue[] {
  const problems: Issue[] = [];
  const before = runsBefore(stages, index);
  for (const [field, source] of Object.entries(stages[index].handoff.payloadMap)) {
    const m = /^\$\.stages\.([\w-]+)\./.exec(source.trim());
    if (!source.trim()) {
      problems.push([
        "payload",
        at(
          `payload field '${field}' has no source.`,
          `das Nutzdaten-Feld '${field}' hat keine Quelle.`,
        ),
      ]);
    } else if (m && !stages.some((o) => o.id === m[1])) {
      problems.push([
        "payload",
        at(
          `payload field '${field}' reads stage '${m[1]}', which does not exist.`,
          `das Nutzdaten-Feld '${field}' liest die Stufe '${m[1]}', die es nicht gibt.`,
        ),
      ]);
    } else if (m && !before.has(m[1])) {
      problems.push([
        "payload",
        at(
          `payload field '${field}' reads stage '${m[1]}'; let this stage wait for it (Starts after).`,
          `das Nutzdaten-Feld '${field}' liest die Stufe '${m[1]}'; lass diese Stufe darauf warten (Startet nach).`,
        ),
      ]);
    }
  }
  return problems;
}

/** The stages a repeat of the stage at `index` may go back to: the ones it
 *  waits for, directly or through others (`_runs_before`), in form order. */
export function repeatBackToOptions(stages: StageDraft[], index: number): string[] {
  const before = runsBefore(stages, index);
  return stages
    .slice(0, index)
    .map((s) => s.id)
    .filter((id) => STAGE_ID.test(id) && before.has(id));
}

/** The outcomes a repeat may go back on: the stage's own, never skipped. */
export function repeatWhenOptions(kind: FlowStageKind): string[] {
  return STAGE_OUTCOMES[kind].filter((o) => o !== "skipped");
}

/** A new rule for the stage at `index`: back to the nearest stage it waits
 *  for, on its failing outcome, the default number of times. */
export function newRepeatDraft(stages: StageDraft[], index: number): RepeatDraft {
  const kind = stages[index].kind;
  return {
    backTo: repeatBackToOptions(stages, index).at(-1) ?? "",
    when: kind === "agent" || kind === "for_each" ? "failed" : "rejected",
    max: DEFAULT_REPEAT_MAX,
  };
}

/** `start` and every stage that waits for it, directly or through others
 *  (`_successors`), over the published edges. */
function successors(stages: StageDraft[], start: string): Set<string> {
  const seen = new Set([start]);
  const edges = stages.map((_, i) => publishedAfter(stages, i).map(refOf));
  let grew = true;
  while (grew) {
    grew = false;
    for (const [i, s] of stages.entries()) {
      if (!seen.has(s.id) && edges[i].some((ref) => seen.has(ref))) {
        seen.add(s.id);
        grew = true;
      }
    }
  }
  return seen;
}

/** The stages the repeat of the stage at `index` runs again: its `backTo`
 *  and every stage downstream of it (`round_set`). Empty without a rule. */
export function roundSet(stages: StageDraft[], index: number): Set<string> {
  const rule = stages[index].repeat;
  return rule && rule.backTo ? successors(stages, rule.backTo) : new Set();
}

/** Whether the stage at `index` is inside some repeat's round set: only
 *  there does `{{repeat.*}}` mean its repeat (elsewhere it is start data). */
export function inRoundSet(stages: StageDraft[], index: number): boolean {
  const id = stages[index].id;
  return stages.some((_, i) => roundSet(stages, i).has(id));
}

/** Why the repeat rule of the stage at `index` cannot be published, as
 *  `StageRepeat` and `_check_repeats` see it: it goes back to a stage it
 *  waits for, on one of its outcomes, 1 to 5 times. Lower-case, for `at`. */
export function repeatRuleProblems(stages: StageDraft[], index: number, t: Tr): string[] {
  const s = stages[index];
  const rule = s.repeat;
  if (!rule) return [];
  const problems: string[] = [];
  const options = repeatWhenOptions(s.kind);
  if (!repeatBackToOptions(stages, index).includes(rule.backTo)) {
    problems.push(
      t(
        "go back only to a stage this one waits for (Starts after), directly or through others.",
        "geh nur zu einer Stufe zurück, auf die diese wartet (Startet nach), direkt oder über andere.",
      ),
    );
  }
  if (!options.includes(rule.when)) {
    problems.push(
      t(
        `go back on one of its outcomes (${options.join(", ")}).`,
        `geh bei einem ihrer Ergebnisse zurück (${options.join(", ")}).`,
      ),
    );
  }
  if (!Number.isInteger(rule.max) || rule.max < MIN_REPEAT_MAX || rule.max > MAX_REPEAT_MAX) {
    problems.push(t("go back 1 to 5 times.", "geh 1- bis 5-mal zurück."));
  }
  return problems;
}

/** Why the stages' repeat rules cannot be published, each with the key of
 *  the stage whose rule it is: each rule's own problems, and no two rules
 *  may share a stage (`_check_repeats`). */
function repeatProblemList(stages: StageDraft[], t: Tr): FlowProblem[] {
  const problems: FlowProblem[] = [];
  const owner = new Map<string, StageDraft>();
  // Named by title, as everywhere on screen.
  const nameOf = (id: string) => {
    const stage = stages.find((x) => x.id === id);
    return stage ? displayName(stage) : id;
  };
  stages.forEach((s, i) => {
    if (!s.repeat) return;
    repeatRuleProblems(stages, i, t).forEach((text) =>
      problems.push(stageProblem(s, "repeat", text)),
    );
    if (!repeatBackToOptions(stages, i).includes(s.repeat.backTo)) return;
    for (const member of [...roundSet(stages, i)].sort()) {
      const other = owner.get(member);
      if (other !== undefined) {
        const [a, b, m] = [displayName(other), displayName(s), nameOf(member)];
        const text = t(
          `Stages '${a}' and '${b}': their repeats overlap (both would run '${m}' again); repeats must not share stages.`,
          `Stufen '${a}' und '${b}': Ihre Wiederholungen überschneiden sich (beide würden '${m}' erneut ausführen); Wiederholungen dürfen keine Stufen teilen.`,
        );
        problems.push({ stageKey: s.key, fieldKey: "repeat", message: text, inline: text });
        return;
      }
      owner.set(member, s);
    }
  });
  return problems;
}

function placeholderPaths(text: string): string[] {
  return [...text.matchAll(PLACEHOLDER)].map((m) => m[1]);
}

/** Why a stage's retries or time limit cannot be published, if so. */
function retryProblems(r: RetryDraft, per: "attempt" | "item", at: Tr): Issue[] {
  const problems: Issue[] = [];
  if (!Number.isInteger(r.retries) || r.retries < 0 || r.retries > MAX_RETRIES) {
    problems.push(["retries", at("retries are 0 to 3.", "Wiederholungen sind 0 bis 3.")]);
  }
  const raw = r.timeoutMinutes.trim();
  const minutes = Number(raw);
  if (
    raw !== "" &&
    (!/^\d+$/.test(raw) || minutes < MIN_TIMEOUT_MINUTES || minutes > MAX_TIMEOUT_MINUTES)
  ) {
    problems.push([
      "timeout",
      per === "attempt"
        ? at(
            "the time limit is empty or 1 to 1440 minutes per attempt.",
            "das Zeitlimit ist leer oder 1 bis 1440 Minuten pro Versuch.",
          )
        : at(
            "the time limit is empty or 1 to 1440 minutes per item.",
            "das Zeitlimit ist leer oder 1 bis 1440 Minuten pro Eintrag.",
          ),
    ]);
  }
  return problems;
}

/** A for-each stage's own problems: its items, item placeholders and result
 *  fields, as `_check_items`, `_check_item_path` and
 *  `_check_item_result_clash` in flow_spec.py see them. */
function forEachProblems(stages: StageDraft[], index: number, at: Tr): Issue[] {
  const problems: Issue[] = [];
  const add = (key: string, message: string) => problems.push([key, message]);
  const fe = stages[index].forEach;
  if (!fe.agentId) add("agent", at("pick an agent.", "wähle einen Agenten."));
  if (!fe.instruction.trim())
    add("instruction", at("write the instruction.", "schreibe die Anweisung."));
  const items = fe.items.trim();
  if (fe.itemsFromStart) {
    if (!START_KEY.test(items) || items === "stages") {
      add(
        "items",
        at(
          "name the start data field that holds the list (letters, digits, '_' and '-').",
          "nenne das Startdaten-Feld mit der Liste (Buchstaben, Ziffern, '_' und '-').",
        ),
      );
    }
  } else if (!items) {
    add("items", at("choose the items to run over.", "wähle die Einträge, über die sie läuft."));
  } else {
    const source = listSources(stages, index).find((s) => s.path === items);
    if (!source) {
      add(
        "items",
        at(
          "the items must be a list result field of an earlier agent stage.",
          "die Einträge müssen ein Listen-Ergebnisfeld einer früheren Agenten-Stufe sein.",
        ),
      );
    } else if (!runsBefore(stages, index).has(source.stageId)) {
      add(
        "items",
        at(
          `let it wait for '${source.stageId}' (Starts after): its items come from there.`,
          `lass sie auf '${source.stageId}' warten (Startet nach): Ihre Einträge kommen von dort.`,
        ),
      );
    }
  }
  const itemFields = itemFieldsOf(stages, index);
  for (const path of placeholderPaths(fe.instruction).filter((p) => ITEM_PATH.test(p))) {
    const parts = path.split(".");
    const shown = `{{${path}}}`;
    if (parts.length > 2 || parts[1] === "") {
      add(
        "instruction",
        at(
          `${shown} must look like {{item}} or {{item.<field>}}.`,
          `${shown} muss wie {{item}} oder {{item.<feld>}} aussehen.`,
        ),
      );
    } else if (itemFields && parts.length === 1) {
      add(
        "instruction",
        at(
          `${shown}: the items have fields; use {{item.<field>}}.`,
          `${shown}: Die Einträge haben Felder; nutze {{item.<feld>}}.`,
        ),
      );
    } else if (itemFields && !itemFields.includes(parts[1])) {
      add(
        "instruction",
        at(
          `${shown} names no field of the items (${itemFields.join(", ")}).`,
          `${shown} nennt kein Feld der Einträge (${itemFields.join(", ")}).`,
        ),
      );
    }
  }
  const tokens = fe.maxTokensPerItem.trim();
  if (
    tokens !== "" &&
    (!/^\d+$/.test(tokens) ||
      Number(tokens) < MIN_TOKENS_PER_ITEM ||
      Number(tokens) > MAX_TOKENS_PER_ITEM)
  ) {
    add(
      "maxTokens",
      at(
        "tokens per item are empty or 10,000 to 2,000,000.",
        "Tokens pro Eintrag sind leer oder 10.000 bis 2.000.000.",
      ),
    );
  }
  const fields = toResultFields(fe.fields);
  if (!resultFieldsValid(fields) || fields.some((f) => f.type === "list")) {
    add(
      "fields",
      at(
        "name every result field and give a choice its options.",
        "benenne jedes Ergebnisfeld und gib einer Auswahl ihre Optionen.",
      ),
    );
  } else if (fields.some((f) => /[.{}]/.test(f.name))) {
    add(
      "fields",
      at(
        "a result field name may not contain '.', '{' or '}'.",
        "ein Ergebnisfeld darf weder '.' noch '{' oder '}' enthalten.",
      ),
    );
  }
  if (fields.some((f) => f.name.toLowerCase() === TASK_COLUMN)) {
    add(
      "fields",
      at(
        "the result field name 'task' is reserved (it holds each item's instruction); choose another.",
        "der Ergebnisfeld-Name 'task' ist reserviert (er hält die Anweisung je Eintrag); wähle einen anderen.",
      ),
    );
  }
  const taken = new Set((itemFields ?? []).map((f) => f.toLowerCase()));
  for (const f of fields.filter((f) => taken.has(f.name.toLowerCase()))) {
    add(
      "fields",
      at(
        `result field '${f.name}' is also a field of the items; choose another name.`,
        `das Ergebnisfeld '${f.name}' ist auch ein Feld der Einträge; wähle einen anderen Namen.`,
      ),
    );
  }
  problems.push(...retryProblems(fe, "item", at));
  return problems;
}

/** One thing keeping the form from publishing; `stageKey` is the stage it
 *  belongs to, null for the flow's own fields. */
export interface FlowProblem {
  stageKey: string | null;
  /** The field of the stage (or of the flow) to fix, as the inspector marks
   *  it with `data-field-key`; absent where the problem is the stage's. */
  fieldKey?: string;
  /** What the problems list says: the stage by its name, then the problem. */
  message: string;
  /** What the field itself says: the problem alone. */
  inline?: string;
}

/** A problem of one field and what it says, lower-case (`_check_*`). */
type Issue = [fieldKey: string, text: string];

const sentence = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

/** A stage's problem, named by what the stage is called on screen. */
function stageProblem(stage: StageDraft, fieldKey: string, text: string): FlowProblem {
  return {
    stageKey: stage.key,
    fieldKey,
    message: `${displayName(stage)}: ${text}`,
    inline: sentence(text),
  };
}

type ProblemForm = { name: string; fromDepartmentId: string; event: string; stages: StageDraft[] };

/** The most stages the canvas can publish: the layout sent along holds a
 *  position per stage, and `PUT /flows` refuses more (`MAX_LAYOUT_STAGES`). */
export const MAX_CANVAS_STAGES = 200;

/** The comparisons a condition may use (`CONDITION_OPS`). */
const CONDITION_OPS = [">", "<", ">=", "<=", "==", "!="];

/** A condition's value: a number, a quoted text, or a single bare word
 *  (`_is_literal`; anything a number parses as is a bare word too). */
function isLiteral(raw: string): boolean {
  if (raw.length >= 2 && raw[0] === raw[raw.length - 1] && (raw[0] === "'" || raw[0] === '"')) {
    return !raw.slice(1, -1).includes(raw[0]);
  }
  return !raw.startsWith("$") && !/[ \t'"]/.test(raw);
}

/** The comparisons a condition may use, as the builder shows them. */
export const CONDITION_OPERATORS: { op: string; sign: string }[] = [
  { op: "==", sign: "=" },
  { op: "!=", sign: "≠" },
  { op: ">", sign: ">" },
  { op: ">=", sign: "≥" },
  { op: "<", sign: "<" },
  { op: "<=", sign: "≤" },
];

/** A condition the builder can show: the path after `$.`, the operator, and
 *  the value as compared, with the quote it is written in ("" for a number
 *  or a bare word). */
export interface ConditionParts {
  path: string;
  op: string;
  value: string;
  quote: "" | '"' | "'";
}

/** A condition read as `_check_condition` reads it (split on whitespace into
 *  path, operator and value); null for anything it refuses. */
export function parseCondition(condition: string): ConditionParts | null {
  const m = /^\s*(\S+)\s+(\S+)\s+([\s\S]+?)\s*$/.exec(condition);
  if (!m) return null;
  const [, path, op, raw] = m;
  if (!CONDITION_OPS.includes(op) || !path.startsWith("$.") || path.length === 2) return null;
  if (!isLiteral(raw)) return null;
  const q = raw[0];
  if (raw.length >= 2 && (q === '"' || q === "'") && raw[raw.length - 1] === q) {
    return { path: path.slice(2), op, value: raw.slice(1, -1), quote: q };
  }
  return { path: path.slice(2), op, value: raw, quote: "" };
}

export function serializeCondition({ path, op, value, quote }: ConditionParts): string {
  return `$.${path} ${op} ${quote}${value}${quote}`;
}

/** The condition as the builder shows it: only one it would write back
 *  exactly as it is; anything else stays text. */
export function builderCondition(condition: string): ConditionParts | null {
  const parts = parseCondition(condition);
  return parts && serializeCondition(parts) === condition ? parts : null;
}

const NUMBER = /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/;

/** The condition with `value` typed in: a number as it is (compared as a
 *  number), anything else quoted (compared as text), in the quote it had
 *  where the text allows; null when no quote can hold it. `asText` keeps a
 *  number quoted: a comparison loaded as text stays one. */
export function conditionWithValue(
  parts: ConditionParts,
  value: string,
  { asText = false }: { asText?: boolean } = {},
): string | null {
  let quote: ConditionParts["quote"];
  if (!asText && NUMBER.test(value)) quote = "";
  else if (parts.quote && !value.includes(parts.quote)) quote = parts.quote;
  else if (!value.includes('"')) quote = '"';
  else if (!value.includes("'")) quote = "'";
  else return null;
  return serializeCondition({ ...parts, value, quote });
}

/** What later stages may read of each stage, by id (`fields` in
 *  `_check_graph`): an agent stage's result fields, a for-each stage's table
 *  and counts; nothing of a handoff or an approval. */
function readableFields(stages: StageDraft[]): Map<string, string[] | null> {
  const out = new Map<string, string[] | null>();
  for (const s of stages) {
    if (out.has(s.id)) continue;
    out.set(
      s.id,
      s.kind === "agent"
        ? toResultFields(s.agent.fields).map((f) => f.name)
        : s.kind === "for_each"
          ? FOR_EACH_RESULT
          : null,
    );
  }
  return out;
}

/** Why a `stages.` path cannot be read, if so (`_check_template_path`):
 *  it must be `stages.<stage>.result.<field>` of an agent or for-each stage
 *  that has that field. Any other path is start data, free-form. */
function stagePathProblem(
  path: string,
  shown: { en: string; de: string },
  form: string,
  readable: Map<string, string[] | null>,
  at: Tr,
): string | null {
  if (!path.startsWith("stages.")) return null;
  const parts = path.split(".");
  if (parts.length !== 4 || parts[2] !== "result") {
    return at(`${shown.en} must look like ${form}.`, `${shown.de} muss wie ${form} aussehen.`);
  }
  const [, ref, , field] = parts;
  if (!readable.has(ref)) {
    return at(
      `${shown.en} reads stage '${ref}', which does not exist.`,
      `${shown.de} liest die Stufe '${ref}', die es nicht gibt.`,
    );
  }
  const fields = readable.get(ref);
  if (!fields) {
    return at(
      `${shown.en} reads stage '${ref}', which is no agent or for-each stage.`,
      `${shown.de} liest die Stufe '${ref}', die keine Agenten- oder Für-jeden-Eintrag-Stufe ist.`,
    );
  }
  if (!fields.includes(field)) {
    return at(
      `${shown.en} reads stage '${ref}', which has no result field '${field}'.`,
      `${shown.de} liest die Stufe '${ref}', die kein Ergebnisfeld '${field}' hat.`,
    );
  }
  return null;
}

/** Why the stage's condition cannot be published, if so (`_check_condition`):
 *  `<path> <operator> <value>`, the path starts with `$.`, the value is a
 *  literal, and a stage result it reads is there and is a scalar. */
function conditionProblem(
  stages: StageDraft[],
  condition: string,
  readable: Map<string, string[] | null>,
  at: Tr,
): string | null {
  const shown = `condition '${condition}'`;
  const shownDe = `Bedingung '${condition}'`;
  const m = /^(\S+)\s+(\S+)\s+([\s\S]+)$/.exec(condition);
  if (!m) {
    return at(
      `the ${shown} must look like $.<path> <operator> <value>.`,
      `die ${shownDe} muss wie $.<pfad> <operator> <wert> aussehen.`,
    );
  }
  const [, path, op, raw] = m;
  if (!CONDITION_OPS.includes(op)) {
    return at(
      `the ${shown} uses an unknown operator '${op}'; use one of ${CONDITION_OPS.join(", ")}.`,
      `die ${shownDe} nutzt einen unbekannten Operator '${op}'; nutze einen von ${CONDITION_OPS.join(", ")}.`,
    );
  }
  if (!path.startsWith("$.") || path.length === 2) {
    return at(
      `the ${shown}: the path must start with '$.'.`,
      `die ${shownDe}: Der Pfad muss mit '$.' beginnen.`,
    );
  }
  if (!isLiteral(raw)) {
    return at(
      `the ${shown}: the value must be a number, a quoted text or a single word.`,
      `die ${shownDe}: Der Wert muss eine Zahl, ein Text in Anführungszeichen oder ein einzelnes Wort sein.`,
    );
  }
  const parts = path.slice(2).split(".");
  if (parts.length === 4 && parts[0] === "stages") {
    const ref = parts[1];
    if (
      stages.some((o) => o.id === ref && o.kind === "for_each") &&
      !FOR_EACH_COUNTS.includes(parts[3])
    ) {
      return at(
        `the ${shown} can read only done, failed or total of for-each stage '${ref}'.`,
        `die ${shownDe} kann von der Für-jeden-Eintrag-Stufe '${ref}' nur done, failed oder total lesen.`,
      );
    }
    const source = stages.find((o) => o.id === ref);
    if (
      source?.kind === "agent" &&
      toResultFields(source.agent.fields).some((f) => f.name === parts[3] && f.type === "list")
    ) {
      return at(
        `the ${shown} reads '${parts[3]}', which is a list; compare a text, a number, a yes/no or a date.`,
        `die ${shownDe} liest '${parts[3]}', eine Liste; vergleiche einen Text, eine Zahl, ein Ja/Nein oder ein Datum.`,
      );
    }
  }
  return stagePathProblem(
    path.slice(2),
    { en: `the ${shown}`, de: `die ${shownDe}` },
    "$.stages.<stage>.result.<field>",
    readable,
    at,
  );
}

/** What the editor knows of the tenant, for problems only it can see. */
export interface ProblemContext {
  /** The registered handoff types' names; null or absent while they are not
   *  loaded (or may not be read), which raises no problem about them. */
  handoffTypes?: ReadonlySet<string> | null;
}

/** What keeps the form from publishing, in the person's words, each with
 *  the stage it belongs to (the canvas marks it; null: the flow's own). */
export function flowProblemList(
  form: ProblemForm,
  t: Tr,
  known: ProblemContext = {},
): FlowProblem[] {
  const list: FlowProblem[] = [];
  if (!form.name.trim() || !form.fromDepartmentId || !form.event.trim()) {
    list.push({
      stageKey: null,
      fieldKey: !form.name.trim()
        ? "flowId"
        : !form.fromDepartmentId
          ? "fromDepartment"
          : undefined,
      message: t(
        "Name the flow and pick its department.",
        "Gib dem Flow einen Namen und wähle seine Abteilung.",
      ),
    });
  }
  if (form.stages.length > MAX_CANVAS_STAGES) {
    list.push({
      stageKey: null,
      message: t(
        `A flow can have at most ${MAX_CANVAS_STAGES} stages on the canvas.`,
        `Ein Flow kann höchstens ${MAX_CANVAS_STAGES} Stufen auf der Arbeitsfläche haben.`,
      ),
    });
  }
  const readable = readableFields(form.stages);
  const seen = new Set<string>();
  form.stages.forEach((s, i) => {
    const problems: Issue[] = [];
    const add = (key: string, message: string) => problems.push([key, message]);
    // Each text the stage writes, by the field it is in.
    const texts: [string, string][] =
      s.kind === "agent"
        ? [["instruction", s.agent.instruction]]
        : s.kind === "approval"
          ? [
              ["approvalTitle", s.approval.title],
              ["approvalDetail", s.approval.detail],
            ]
          : [];
    // Inside a round set `repeat.` is the stage's repeat (`_check_repeat_path`).
    const ownTexts: [string, string][] =
      s.kind === "for_each" ? [["instruction", s.forEach.instruction]] : texts;
    const repeats = inRoundSet(form.stages, i);
    if (s.title.trim().length > MAX_TITLE_LENGTH) {
      add(
        "title",
        t(
          `the title is longer than ${MAX_TITLE_LENGTH} characters.`,
          `der Titel ist länger als ${MAX_TITLE_LENGTH} Zeichen.`,
        ),
      );
    }
    if (repeats) {
      for (const [key, text] of ownTexts) {
        const wrong = placeholderPaths(text).filter(
          (p) => REPEAT_PATH.test(p) && !REPEAT_PLACEHOLDERS.includes(p),
        );
        for (const path of new Set(wrong)) {
          add(
            key,
            t(
              `{{${path}}} -- a stage that can repeat reads {{repeat.reason}}, {{repeat.round}} or {{repeat.previous}}.`,
              `{{${path}}} -- eine Stufe, die sich wiederholen kann, liest {{repeat.reason}}, {{repeat.round}} oder {{repeat.previous}}.`,
            ),
          );
        }
      }
    }
    const itemIn = texts.find(([, text]) => placeholderPaths(text).some((p) => ITEM_PATH.test(p)));
    if (itemIn) {
      add(
        itemIn[0],
        t(
          "only a for-each stage's instruction can read the current item ({{item}}).",
          "nur die Anweisung einer Für-jeden-Eintrag-Stufe kann den aktuellen Eintrag ({{item}}) lesen.",
        ),
      );
    }
    if (!STAGE_ID.test(s.id)) {
      add(
        "id",
        t(
          "the id may only use letters, digits, '_' and '-'.",
          "die ID darf nur Buchstaben, Ziffern, '_' und '-' enthalten.",
        ),
      );
    } else if (seen.has(s.id)) {
      add("id", t(`the id '${s.id}' is used twice.`, `die ID '${s.id}' kommt zweimal vor.`));
    }
    seen.add(s.id);
    // What the server reads of other stages: the stage's texts' `stages.`
    // placeholders (`_check_template_path`) and its condition.
    const reported = new Set<string>();
    for (const [key, text] of ownTexts) {
      const paths = placeholderPaths(text).filter(
        (p) => !ITEM_PATH.test(p) && !(repeats && REPEAT_PATH.test(p)),
      );
      for (const path of new Set(paths)) {
        if (reported.has(path)) continue;
        reported.add(path);
        const problem = stagePathProblem(
          path,
          { en: `{{${path}}}`, de: `{{${path}}}` },
          "{{stages.<stage>.result.<field>}}",
          readable,
          t,
        );
        if (problem) add(key, problem);
      }
    }
    const condition = s.condition.trim();
    if (condition) {
      const problem = conditionProblem(form.stages, condition, readable, t);
      if (problem) add("condition", problem);
    }
    if (s.kind === "handoff") {
      if (!s.handoff.toDepartmentId || !s.handoff.type.trim()) {
        add(
          !s.handoff.toDepartmentId ? "toDepartment" : "handoffType",
          t(
            "pick the department and the handoff type.",
            "wähle die Abteilung und den Übergabetyp.",
          ),
        );
      } else if (known.handoffTypes && !known.handoffTypes.has(s.handoff.type.trim())) {
        // The engine finds the type by name when the stage fires; without
        // it the run fails there (and publishing refuses it).
        const type = s.handoff.type.trim();
        add(
          "handoffType",
          t(
            `the handoff type '${type}' is not registered; pick one that is.`,
            `der Übergabetyp '${type}' ist nicht angelegt; wähle einen angelegten.`,
          ),
        );
      }
      problems.push(...payloadMapProblems(form.stages, i, t));
    } else if (s.kind === "agent") {
      const fields = toResultFields(s.agent.fields);
      if (!s.agent.agentId) add("agent", t("pick an agent.", "wähle einen Agenten."));
      if (!s.agent.instruction.trim())
        add("instruction", t("write the instruction.", "schreibe die Anweisung."));
      if (!resultFieldsValid(fields)) {
        add(
          "fields",
          t(
            "name every result field and give a choice its options.",
            "benenne jedes Ergebnisfeld und gib einer Auswahl ihre Optionen.",
          ),
        );
      } else if (
        fields.some((f) => [f, ...(f.item_fields ?? [])].some((g) => /[.{}]/.test(g.name)))
      ) {
        add(
          "fields",
          t(
            "a result field name may not contain '.', '{' or '}'.",
            "ein Ergebnisfeld darf weder '.' noch '{' oder '}' enthalten.",
          ),
        );
      }
      problems.push(...retryProblems(s.agent, "attempt", t));
    } else if (s.kind === "for_each") {
      problems.push(...forEachProblems(form.stages, i, t));
    } else {
      const hours = s.approval.expiresAfterHours;
      if (!s.approval.departmentId || !s.approval.title.trim()) {
        add(
          !s.approval.departmentId ? "department" : "approvalTitle",
          t(
            "pick the department and write a title.",
            "wähle die Abteilung und schreibe einen Titel.",
          ),
        );
      }
      if (!Number.isInteger(hours) || hours < MIN_EXPIRY_HOURS || hours > MAX_EXPIRY_HOURS) {
        add(
          "expires",
          t(
            "the approval expires after 1 to 720 hours.",
            "die Freigabe läuft nach 1 bis 720 Stunden ab.",
          ),
        );
      }
    }
    list.push(...problems.map(([fieldKey, text]) => stageProblem(s, fieldKey, text)));
  });
  list.push(...repeatProblemList(form.stages, t));
  return list;
}

// The spec fields the draft models, per level: everything else is `extra`.
// `extra` is filtered by these before it is written back, so it can never add
// or override one, even one the draft writes only sometimes (`after`,
// `condition`, `retries`, ...).
const SPEC_KEYS = ["id", "version", "trigger", "stages"];
const TRIGGER_KEYS = ["event", "from_department_id"];
const STAGE_KEYS = [
  "id",
  "title",
  "kind",
  "after",
  "after_all",
  "condition",
  "repeat",
  "handoff",
  "agent",
  "for_each",
  "approval",
];
const HANDOFF_KEYS = ["type", "to_department_id", "gate", "payload_map"];
const AGENT_KEYS = ["agent_id", "instruction", "result_fields", "retries", "timeout_minutes"];
const FOR_EACH_KEYS = [...AGENT_KEYS, "items", "max_tokens_per_item"];
const APPROVAL_KEYS = ["department_id", "title", "detail", "expires_after_hours"];
const REPEAT_KEYS = ["back_to", "when", "max"];

/** `raw` without the fields the draft models. */
function rest(raw: Raw | undefined, modelled: string[]): Extra {
  return Object.fromEntries(Object.entries(raw ?? {}).filter(([k]) => !modelled.includes(k)));
}

/** Retries and time limit, left out at their defaults (none), so a stage
 *  without them publishes as before. */
function retrySpec(r: RetryDraft): Record<string, number> {
  const out: Record<string, number> = {};
  if (r.retries > 0) out.retries = r.retries;
  if (r.timeoutMinutes.trim()) out.timeout_minutes = Number(r.timeoutMinutes.trim());
  return out;
}

function toSpecStage(stage: StageDraft, after: string[]): Record<string, unknown> {
  // What the draft does not model goes first, without any key it does model.
  const out: Record<string, unknown> = {
    ...rest(stage.extra, STAGE_KEYS),
    id: stage.id,
    // Only a titled stage carries one, so untitled specs publish as before.
    ...(stage.title.trim() ? { title: stage.title.trim() } : {}),
    kind: stage.kind,
  };
  if (after.length > 0) {
    if (stage.joinAll) out.after_all = after;
    else out.after = after.length === 1 ? after[0] : after;
  }
  if (stage.condition.trim()) out.condition = stage.condition.trim();
  if (stage.kind === "handoff") {
    out.handoff = {
      ...rest(stage.handoff.extra, HANDOFF_KEYS),
      type: stage.handoff.type.trim(),
      to_department_id: stage.handoff.toDepartmentId,
      gate: stage.handoff.gate,
      // Left out when empty: the server's default (none) applies.
      ...(Object.keys(stage.handoff.payloadMap).length > 0
        ? { payload_map: { ...stage.handoff.payloadMap } }
        : {}),
    };
  } else if (stage.kind === "agent") {
    out.agent = {
      ...rest(stage.agent.extra, AGENT_KEYS),
      agent_id: stage.agent.agentId,
      instruction: stage.agent.instruction,
      result_fields: toResultFields(stage.agent.fields),
      ...retrySpec(stage.agent),
    };
  } else if (stage.kind === "for_each") {
    out.for_each = {
      ...rest(stage.forEach.extra, FOR_EACH_KEYS),
      agent_id: stage.forEach.agentId,
      items: stage.forEach.items.trim(),
      instruction: stage.forEach.instruction,
      result_fields: toResultFields(stage.forEach.fields),
      ...retrySpec(stage.forEach),
      // Left out when empty: the server's default applies.
      ...(stage.forEach.maxTokensPerItem.trim()
        ? { max_tokens_per_item: Number(stage.forEach.maxTokensPerItem.trim()) }
        : {}),
    };
  } else {
    out.approval = {
      ...rest(stage.approval.extra, APPROVAL_KEYS),
      department_id: stage.approval.departmentId,
      title: stage.approval.title.trim(),
      detail: stage.approval.detail,
      expires_after_hours: stage.approval.expiresAfterHours,
    };
  }
  // Only a stage with a rule carries one, so other specs publish as before.
  if (stage.repeat) {
    out.repeat = {
      ...rest(stage.repeat.extra, REPEAT_KEYS),
      back_to: stage.repeat.backTo,
      when: stage.repeat.when,
      max: stage.repeat.max,
    };
  }
  return out;
}

/** The spec v2 the form publishes as `version`. `extra` and `triggerExtra`
 *  are a loaded spec's fields the form does not model, written back as they
 *  came. */
export function buildFlowSpec(
  form: {
    id: string;
    event: string;
    fromDepartmentId: string;
    stages: StageDraft[];
    extra?: Extra;
    triggerExtra?: Extra;
  },
  version: string,
): Record<string, unknown> {
  return {
    ...rest(form.extra, SPEC_KEYS),
    id: form.id,
    version,
    trigger: {
      ...rest(form.triggerExtra, TRIGGER_KEYS),
      event: form.event.trim(),
      from_department_id: form.fromDepartmentId,
    },
    stages: form.stages.map((s, i) => toSpecStage(s, publishedAfter(form.stages, i))),
  };
}

type Raw = Record<string, unknown>;

const isRaw = (v: unknown): v is Raw => typeof v === "object" && v !== null && !Array.isArray(v);
const asRaw = (v: unknown): Raw => (isRaw(v) ? v : {});
const text = (v: unknown): string => (typeof v === "string" ? v : "");
const strings = (v: unknown): string[] =>
  typeof v === "string" ? [v] : Array.isArray(v) ? v.filter((x) => typeof x === "string") : [];

/** Retries and time limit as the form holds them: 0 and empty for none. */
function retryDraft(raw: Raw): RetryDraft {
  return {
    retries: typeof raw.retries === "number" ? raw.retries : 0,
    timeoutMinutes: typeof raw.timeout_minutes === "number" ? String(raw.timeout_minutes) : "",
  };
}

const resultFieldDrafts = (v: unknown): ResultFieldDraft[] =>
  toResultFieldDrafts(Array.isArray(v) ? (v as ResultColumn[]) : []);

function stageFromSpec(raw: Raw, index: number): StageDraft {
  const id = text(raw.id);
  // Stable for the same spec and apart from `newStageDraft`'s keys.
  const stage = blankStage(`loaded-${index}-${id}`, id);
  stage.title = text(raw.title);
  stage.kind = (text(raw.kind) || "handoff") as FlowStageKind;
  stage.joinAll = raw.after_all != null;
  stage.after = strings(stage.joinAll ? raw.after_all : raw.after);
  stage.condition = text(raw.condition);
  stage.extra = rest(raw, STAGE_KEYS);
  // Only the stage's own kind carries a body (`Stage._check_shape`).
  const body = asRaw(raw[stage.kind]);
  if (stage.kind === "handoff") {
    stage.handoff = {
      type: text(body.type),
      toDepartmentId: text(body.to_department_id),
      gate: text(body.gate) || "auto",
      payloadMap: Object.fromEntries(
        Object.entries(asRaw(body.payload_map)).map(([k, v]) => [k, text(v)]),
      ),
      extra: rest(body, HANDOFF_KEYS),
    };
  } else if (stage.kind === "agent") {
    stage.agent = {
      agentId: text(body.agent_id),
      name: "",
      instruction: text(body.instruction),
      fields: resultFieldDrafts(body.result_fields),
      ...retryDraft(body),
      extra: rest(body, AGENT_KEYS),
    };
  } else if (stage.kind === "for_each") {
    const items = text(body.items);
    stage.forEach = {
      agentId: text(body.agent_id),
      name: "",
      items,
      // A start data key, as `_check_items` tells it from a list result.
      itemsFromStart: START_KEY.test(items) && items !== "stages",
      instruction: text(body.instruction),
      fields: resultFieldDrafts(body.result_fields),
      ...retryDraft(body),
      maxTokensPerItem:
        typeof body.max_tokens_per_item === "number" ? String(body.max_tokens_per_item) : "",
      extra: rest(body, FOR_EACH_KEYS),
    };
  } else {
    stage.approval = {
      departmentId: text(body.department_id),
      title: text(body.title),
      detail: text(body.detail),
      expiresAfterHours:
        typeof body.expires_after_hours === "number"
          ? body.expires_after_hours
          : DEFAULT_EXPIRY_HOURS,
      extra: rest(body, APPROVAL_KEYS),
    };
  }
  if (isRaw(raw.repeat)) {
    const r = raw.repeat;
    stage.repeat = {
      backTo: text(r.back_to),
      when: text(r.when),
      max: typeof r.max === "number" ? r.max : DEFAULT_REPEAT_MAX,
      extra: rest(r, REPEAT_KEYS),
    };
  }
  return stage;
}

/** A published spec as the form edits it, the inverse of `buildFlowSpec`:
 *  stages in spec order (moved only where a stage waits for a later one),
 *  and every field the form does not model kept in `extra` (spec, trigger,
 *  stage and body) so publishing it again drops nothing. */
export function specToDraft(spec: Raw): {
  id: string;
  trigger: { fromDepartmentId: string; event: string };
  stages: StageDraft[];
  extra: Extra;
  triggerExtra: Extra;
} {
  const trigger = asRaw(spec.trigger);
  const stages = Array.isArray(spec.stages) ? spec.stages : [];
  return {
    id: text(spec.id),
    trigger: {
      fromDepartmentId: text(trigger.from_department_id),
      event: text(trigger.event),
    },
    // A spec may list a stage before one it waits for; `publishedAfter`
    // keeps only edges to earlier stages, so sort or lose those edges.
    stages: topoSort(stages.map((s, i) => stageFromSpec(asRaw(s), i))),
    extra: rest(spec, SPEC_KEYS),
    triggerExtra: rest(trigger, TRIGGER_KEYS),
  };
}

const SEMVER = /^(\d+)\.(\d+)\.(\d+)$/;

/** The version to publish after `current`: its patch bumped for `x.y.z`;
 *  for any other (a plugin's "1.0" or "v2") `1.0.<versions + 1>`, one past
 *  the flow's `versionCount` versions; 1.0.0 for a new flow. */
export function nextVersion(current: string | null, versionCount: number): string {
  if (current === null) return "1.0.0";
  const m = SEMVER.exec(current);
  if (m) return `${m[1]}.${m[2]}.${Number(m[3]) + 1}`;
  return `1.0.${versionCount + 1}`;
}

export function kindLabel(kind: FlowStageKind, t: Tr): string {
  switch (kind) {
    case "handoff":
      return t("Handoff", "Übergabe");
    case "agent":
      return t("Agent", "Agent");
    case "approval":
      return t("Approval", "Freigabe");
    case "for_each":
      return t("For each item", "Für jeden Eintrag");
  }
}
