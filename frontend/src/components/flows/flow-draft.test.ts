import { describe, expect, it } from "vitest";

import {
  buildFlowSpec,
  builderCondition,
  conditionWithValue,
  parseCondition,
  serializeCondition,
  displayName,
  flowProblemList,
  itemPlaceholders,
  inRoundSet,
  listSources,
  MAX_SLUG_LENGTH,
  newRepeatDraft,
  newStageDraft,
  nextVersion,
  publishedAfter,
  repeatBackToOptions,
  repeatWhenOptions,
  roundSet,
  resultPlaceholders,
  slugifyStageId,
  specToDraft,
  STAGE_ID,
  type StageDraft,
} from "@/components/flows/flow-draft";
import { emptyResultField, type ResultFieldDraft } from "@/lib/result-fields";
import { CUSTOMER_ONBOARDING_SPEC, QUOTE_TO_CASH_SPEC } from "@/test/demo-flow-specs";
import { AGENT_A, DEPT_OPS, DEPT_SALES, EVERY_FIELD } from "@/test/flow-every-field-spec";

const t = (en: string) => en;

const field = (name: string, over: Partial<ResultFieldDraft> = {}): ResultFieldDraft => ({
  ...emptyResultField(),
  name,
  ...over,
});

/** An agent stage `assess` returning a list `positions` of {article, qty}
 *  and a plain `summary`. */
function assessStage(): StageDraft {
  const s = newStageDraft("assess");
  s.kind = "agent";
  s.agent = {
    ...s.agent,
    agentId: "a-1",
    instruction: "List the lines",
    fields: [
      field("positions", { type: "list", itemFields: [field("article"), field("qty")] }),
      field("summary"),
    ],
  };
  return s;
}

function forEachStage(over: Partial<StageDraft["forEach"]> = {}): StageDraft {
  const s = newStageDraft("price");
  s.kind = "for_each";
  s.after = ["assess.completed"];
  s.forEach = {
    ...s.forEach,
    agentId: "a-2",
    items: "stages.assess.result.positions",
    itemsFromStart: false,
    instruction: "Price {{item.article}} x {{item.qty}}",
    fields: [field("price", { type: "number" })],
    ...over,
  };
  return s;
}

const form = (stages: StageDraft[]) => ({
  name: "Quote",
  fromDepartmentId: "d-sales",
  event: "work.requested",
  stages,
});

/** What keeps the form from publishing, as messages. */
const flowProblems = (f: Parameters<typeof flowProblemList>[0], tr: typeof t) =>
  flowProblemList(f, tr).map((p) => p.message);

describe("for-each authoring", () => {
  it("publishes a for-each stage with its items, retries and time limit", () => {
    const stages = [assessStage(), forEachStage({ retries: 2, timeoutMinutes: "30" })];
    const spec = buildFlowSpec({ id: "quote", ...form(stages) }, "1.0.0");
    expect((spec.stages as unknown[])[1]).toEqual({
      id: "price",
      kind: "for_each",
      after: "assess.completed",
      for_each: {
        agent_id: "a-2",
        items: "stages.assess.result.positions",
        instruction: "Price {{item.article}} x {{item.qty}}",
        result_fields: [{ name: "price", description: "", type: "number" }],
        retries: 2,
        timeout_minutes: 30,
      },
    });
  });

  it("publishes a start data key as the items and leaves default retries out", () => {
    const s = forEachStage({ items: " lines ", itemsFromStart: true, instruction: "{{item}}" });
    s.after = [];
    const spec = buildFlowSpec({ id: "quote", ...form([s]) }, "1.0.0");
    const body = (spec.stages as { for_each: Record<string, unknown> }[])[0].for_each;
    expect(body.items).toBe("lines");
    expect(body).not.toHaveProperty("retries");
    expect(body).not.toHaveProperty("timeout_minutes");
  });

  it("gives an agent stage retries and a time limit per attempt", () => {
    const a = assessStage();
    a.agent.retries = 1;
    a.agent.timeoutMinutes = "15";
    const spec = buildFlowSpec({ id: "quote", ...form([a]) }, "1.0.0");
    expect((spec.stages as { agent: Record<string, unknown> }[])[0].agent).toMatchObject({
      retries: 1,
      timeout_minutes: 15,
    });
  });

  it("offers only list result fields of earlier agent stages as items", () => {
    const later = assessStage();
    later.id = "later";
    const stages = [assessStage(), forEachStage(), later];
    expect(listSources(stages, 1).map((s) => s.path)).toEqual(["stages.assess.result.positions"]);
    expect(listSources(stages, 0)).toEqual([]);
    expect(listSources(stages, 1)[0].itemFields).toEqual(["article", "qty"]);
  });

  it("offers the chosen source's item fields as chips, or {{item}} for start data", () => {
    const stages = [assessStage(), forEachStage()];
    expect(itemPlaceholders(stages, 1)).toEqual(["item.article", "item.qty"]);
    stages[1] = forEachStage({ items: "lines", itemsFromStart: true });
    expect(itemPlaceholders(stages, 1)).toEqual(["item"]);
    stages[1] = forEachStage({ items: "" });
    expect(itemPlaceholders(stages, 1)).toEqual([]);
  });

  it("lets later stages read a for-each stage's counts and table", () => {
    const stages = [assessStage(), forEachStage(), newStageDraft("after")];
    const texts = resultPlaceholders(stages, 2);
    expect(texts).toEqual(
      expect.arrayContaining([
        "stages.price.result.done",
        "stages.price.result.failed",
        "stages.price.result.total",
        "stages.price.result.rows",
      ]),
    );
    // The table is no scalar: a condition compares the counts only.
    const conditions = resultPlaceholders(stages, 2, { condition: true });
    expect(conditions).toContain("stages.price.result.failed");
    expect(conditions).not.toContain("stages.price.result.rows");
    // A for-each stage's own result fields are its table's columns, not paths.
    expect(texts).not.toContain("stages.price.result.price");
  });
});

describe("for-each validation", () => {
  const problems = (stages: StageDraft[]) => flowProblems(form(stages), t);

  it("accepts a well-formed for-each stage", () => {
    expect(problems([assessStage(), forEachStage()])).toEqual([]);
  });

  it("refuses items that are no list result of an earlier stage", () => {
    expect(
      problems([assessStage(), forEachStage({ items: "stages.assess.result.summary" })]),
    ).toEqual([expect.stringContaining("list result field of an earlier agent stage")]);
    expect(problems([assessStage(), forEachStage({ items: "" })])).toEqual([
      expect.stringContaining("choose the items"),
    ]);
  });

  it("refuses a source the stage does not wait for", () => {
    const fe = forEachStage();
    fe.after = [];
    expect(problems([assessStage(), fe])).toEqual([expect.stringContaining("wait for 'assess'")]);
  });

  it("refuses a bad start data key", () => {
    expect(
      problems([forEachStage({ items: "a.b", itemsFromStart: true, instruction: "x" })]),
    ).toEqual([expect.stringContaining("start data field")]);
  });

  it("accepts a start data key with letters beyond ASCII, as Python's \\w does", () => {
    expect(
      problems([forEachStage({ items: "positionen_ä", itemsFromStart: true, instruction: "x" })]),
    ).toEqual([]);
  });

  it("refuses a condition that reads a for-each stage's rows", () => {
    const after = newStageDraft("after");
    after.handoff.toDepartmentId = "d-finance";
    after.condition = "$.stages.price.result.rows > 0";
    expect(problems([assessStage(), forEachStage(), after])).toEqual([
      expect.stringContaining("only done, failed or total of for-each stage 'price'"),
    ]);
    after.condition = "$.stages.price.result.failed > 0";
    expect(problems([assessStage(), forEachStage(), after])).toEqual([]);
  });

  it("refuses a condition that reads a list result field", () => {
    const after = newStageDraft("after");
    after.handoff.toDepartmentId = "d-finance";
    after.after = ["assess.completed"];
    after.condition = "$.stages.assess.result.positions > 0";
    expect(problems([assessStage(), after])).toEqual([
      expect.stringContaining("'positions', which is a list"),
    ]);
    after.condition = "$.stages.assess.result.summary == done";
    expect(problems([assessStage(), after])).toEqual([]);
  });

  it("offers no list result field as a condition chip", () => {
    const after = newStageDraft("after");
    const stages = [assessStage(), after];
    expect(resultPlaceholders(stages, 1)).toContain("stages.assess.result.positions");
    const conditions = resultPlaceholders(stages, 1, { condition: true });
    expect(conditions).toContain("stages.assess.result.summary");
    expect(conditions).not.toContain("stages.assess.result.positions");
  });

  it("offers no condition chip the server would split at a space", () => {
    const assess = assessStage();
    assess.agent.fields = [...assess.agent.fields, field("due date")];
    const stages = [assess, newStageDraft("after")];
    expect(resultPlaceholders(stages, 1)).toContain("stages.assess.result.due date");
    const conditions = resultPlaceholders(stages, 1, { condition: true });
    expect(conditions).toContain("stages.assess.result.summary");
    expect(conditions).not.toContain("stages.assess.result.due date");
  });

  it("publishes tokens per item only when set, and refuses them out of range", () => {
    const set = forEachStage({ maxTokensPerItem: "250000" });
    const spec = buildFlowSpec({ id: "quote", ...form([assessStage(), set]) }, "1.0.0");
    const body = (spec.stages as { for_each: Record<string, unknown> }[])[1].for_each;
    expect(body.max_tokens_per_item).toBe(250_000);
    const unset = buildFlowSpec({ id: "quote", ...form([assessStage(), forEachStage()]) }, "1.0.0");
    expect(
      (unset.stages as { for_each: Record<string, unknown> }[])[1].for_each,
    ).not.toHaveProperty("max_tokens_per_item");
    for (const raw of ["9999", "2000001", "1.5", "x"]) {
      expect(problems([assessStage(), forEachStage({ maxTokensPerItem: raw })])).toEqual([
        expect.stringContaining("10,000 to 2,000,000"),
      ]);
    }
    expect(problems([assessStage(), forEachStage({ maxTokensPerItem: "10000" })])).toEqual([]);
  });

  it("refuses a result field named task or named like an item field", () => {
    expect(problems([assessStage(), forEachStage({ fields: [field("Task")] })])).toEqual([
      expect.stringContaining("'task' is reserved"),
    ]);
    expect(problems([assessStage(), forEachStage({ fields: [field("Article")] })])).toEqual([
      expect.stringContaining("'Article' is also a field of the items"),
    ]);
  });

  it("refuses an item placeholder the source does not have", () => {
    expect(problems([assessStage(), forEachStage({ instruction: "{{item.colour}}" })])).toEqual([
      expect.stringContaining("{{item.colour}}"),
    ]);
    expect(problems([assessStage(), forEachStage({ instruction: "{{item}}" })])).toEqual([
      expect.stringContaining("{{item.<field>}}"),
    ]);
  });

  it("refuses an item placeholder outside a for-each stage", () => {
    const a = assessStage();
    a.agent.instruction = "Look at {{item.article}}";
    expect(problems([a])).toEqual([expect.stringContaining("for-each")]);
  });

  it("refuses retries and time limits out of range on agent and for-each stages", () => {
    const a = assessStage();
    a.agent.retries = 4;
    expect(problems([a])).toEqual([expect.stringContaining("0 to 3")]);
    a.agent.retries = 0;
    a.agent.timeoutMinutes = "0";
    expect(problems([a])).toEqual([expect.stringContaining("1 to 1440")]);
    a.agent.timeoutMinutes = "";
    expect(problems([a, forEachStage({ timeoutMinutes: "1441" })])).toEqual([
      expect.stringContaining("1 to 1440"),
    ]);
    expect(problems([a, forEachStage({ timeoutMinutes: "1.5" })])).toEqual([
      expect.stringContaining("1 to 1440"),
    ]);
  });
});

/** A stage of `kind` waiting for `after`, with a filled-in body. */
function plain(id: string, kind: StageDraft["kind"], after: string[] = []): StageDraft {
  const s = newStageDraft(id);
  s.kind = kind;
  s.after = after;
  s.agent = { ...s.agent, agentId: "a-1", instruction: "Write", fields: [field("text")] };
  s.approval = { ...s.approval, departmentId: "d-finance", title: "Go?" };
  s.handoff = { ...s.handoff, toDepartmentId: "d-finance" };
  return s;
}

/** draft -> finance (repeats back to draft on rejected) -> notify, and a
 *  side stage `audit` that starts with the run. */
function offerStages(): StageDraft[] {
  const finance = plain("finance", "approval", ["draft.completed"]);
  finance.repeat = { backTo: "draft", when: "rejected", max: 2 };
  return [
    plain("draft", "agent"),
    finance,
    plain("notify", "agent", ["finance.approved"]),
    plain("audit", "agent"),
  ];
}

describe("repeat authoring", () => {
  it("goes back only to stages that run before this one", () => {
    const stages = offerStages();
    stages.splice(2, 0, plain("legal", "approval", ["finance.approved"]));
    // notify now waits for legal, which waits for finance, which waits for draft.
    stages[3].after = ["legal.approved"];
    expect(repeatBackToOptions(stages, 0)).toEqual([]);
    expect(repeatBackToOptions(stages, 1)).toEqual(["draft"]);
    expect(repeatBackToOptions(stages, 3)).toEqual(["draft", "finance", "legal"]);
    // audit waits for nothing: an earlier stage in the list is no predecessor.
    expect(repeatBackToOptions(stages, 4)).toEqual([]);
  });

  it("repeats on the stage's outcomes, never on skipped", () => {
    expect(repeatWhenOptions("approval")).toEqual(["approved", "rejected"]);
    expect(repeatWhenOptions("agent")).toEqual(["completed", "failed"]);
    expect(repeatWhenOptions("handoff")).toEqual(["completed", "rejected"]);
    expect(repeatWhenOptions("for_each")).toEqual(["completed", "failed"]);
  });

  it("starts a rule at the nearest earlier stage, on the failing outcome, 3 times", () => {
    const stages = offerStages();
    expect(newRepeatDraft(stages, 1)).toEqual({ backTo: "draft", when: "rejected", max: 3 });
    expect(newRepeatDraft(stages, 2)).toEqual({ backTo: "finance", when: "failed", max: 3 });
  });

  it("runs back_to and everything downstream of it again", () => {
    const stages = offerStages();
    expect([...roundSet(stages, 1)].sort()).toEqual(["draft", "finance", "notify"]);
    expect(roundSet(stages, 0).size).toBe(0);
    expect(stages.map((_, i) => inRoundSet(stages, i))).toEqual([true, true, true, false]);
  });

  it("publishes a rule only where one is set, so other specs stay the same", () => {
    const stages = offerStages();
    const spec = buildFlowSpec({ id: "offer", ...form(stages) }, "1.0.0");
    const out = spec.stages as Record<string, unknown>[];
    expect(out[1].repeat).toEqual({ back_to: "draft", when: "rejected", max: 2 });
    for (const i of [0, 2, 3]) expect(out[i]).not.toHaveProperty("repeat");
    expect(flowProblems(form(stages), t)).toEqual([]);
  });

  it("refuses a rule going back to a stage that does not run before it", () => {
    const stages = offerStages();
    stages[1].repeat = { backTo: "audit", when: "rejected", max: 2 };
    expect(flowProblems(form(stages), t)).toEqual([
      "finance: go back only to a stage this one waits for (Starts after), directly or through others.",
    ]);
  });

  it("refuses an outcome the stage cannot end with and a max outside 1 to 5", () => {
    const stages = offerStages();
    stages[1].repeat = { backTo: "draft", when: "skipped", max: 6 };
    expect(flowProblems(form(stages), t)).toEqual([
      "finance: go back on one of its outcomes (approved, rejected).",
      "finance: go back 1 to 5 times.",
    ]);
    stages[1].repeat = { backTo: "draft", when: "failed", max: 0 };
    expect(flowProblems(form(stages), t)).toHaveLength(2);
  });

  it("refuses two rules whose round sets overlap", () => {
    const stages = offerStages();
    stages[2].repeat = { backTo: "finance", when: "failed", max: 1 };
    expect(flowProblems(form(stages), t)).toEqual([
      "Stages 'finance' and 'notify': their repeats overlap (both would run 'finance' again); repeats must not share stages.",
    ]);
    // Stages with a title go by it.
    stages[1].title = "Finance check";
    stages[2].title = "Notify the customer";
    expect(flowProblems(form(stages), t)).toEqual([
      "Stages 'Finance check' and 'Notify the customer': their repeats overlap (both would run 'Finance check' again); repeats must not share stages.",
    ]);
    // A rule over a separate part of the flow is fine.
    const separate = offerStages();
    separate.push(plain("recheck", "agent", ["audit.completed"]));
    separate[4].repeat = { backTo: "audit", when: "failed", max: 1 };
    expect(flowProblems(form(separate), t)).toEqual([]);
  });

  it("refuses an unknown {{repeat.*}} inside a round set, not outside one", () => {
    const stages = offerStages();
    stages[0].agent.instruction = "Revise: {{repeat.reason}} {{repeat.why}}";
    stages[3].agent.instruction = "Audit {{repeat.why}}"; // start data out here
    expect(flowProblems(form(stages), t)).toEqual([
      "draft: {{repeat.why}} -- a stage that can repeat reads {{repeat.reason}}, {{repeat.round}} or {{repeat.previous}}.",
    ]);
  });
});

describe("repeats follow the published edges", () => {
  it("drops a tick left behind by a kind change, as the spec does", () => {
    const stages = offerStages();
    stages[0].kind = "approval"; // finance still has draft.completed ticked
    expect(stages[1].after).toEqual(["draft.completed"]);
    expect(publishedAfter(stages, 1)).toEqual([]);
    expect(repeatBackToOptions(stages, 1)).toEqual([]);
    const spec = buildFlowSpec({ id: "offer", ...form(stages) }, "1.0.0");
    expect((spec.stages as Record<string, unknown>[])[1]).not.toHaveProperty("after");
    expect(flowProblems(form(stages), t)).toEqual([
      "finance: go back only to a stage this one waits for (Starts after), directly or through others.",
    ]);
    // Neither finance nor notify is downstream of draft any more.
    expect([...roundSet(stages, 1)]).toEqual(["draft"]);
    expect(stages.map((_, i) => inRoundSet(stages, i))).toEqual([true, false, false, false]);
  });

  it("finds no overlap through a stale tick", () => {
    const stages = offerStages();
    const recheck = plain("recheck", "agent", ["audit.completed"]);
    recheck.repeat = { backTo: "audit", when: "failed", max: 1 };
    stages.push(recheck);
    // draft is an agent: draft.rejected is no outcome of it, so no edge.
    stages[3].after = ["draft.rejected"];
    expect(roundSet(stages, 1).has("audit")).toBe(false);
    expect(flowProblems(form(stages), t)).toEqual([]);
    // Ticked for real, audit joins finance's round set and the rules clash.
    stages[3].after = ["draft.completed"];
    expect(flowProblems(form(stages), t)).toEqual([
      "Stages 'finance' and 'recheck': their repeats overlap (both would run 'audit' again); repeats must not share stages.",
    ]);
  });
});

type Spec = Record<string, unknown>;

/** Load a published spec into the editor and publish it again unchanged. */
function republish(spec: Spec): Spec {
  const draft = specToDraft(spec);
  return buildFlowSpec(
    {
      id: draft.id,
      event: draft.trigger.event,
      fromDepartmentId: draft.trigger.fromDepartmentId,
      stages: draft.stages,
      extra: draft.extra,
      triggerExtra: draft.triggerExtra,
    },
    spec.version as string,
  );
}

/** The server's defaults written out (flow_spec.py): `kind` handoff and a
 *  handoff's `gate` auto. Only what the seeded specs leave out. */
function withDefaults(spec: Spec): Spec {
  return {
    ...spec,
    stages: (spec.stages as Spec[]).map((s) => ({
      kind: "handoff",
      ...s,
      ...(s.handoff ? { handoff: { gate: "auto", ...(s.handoff as Spec) } } : {}),
    })),
  };
}

describe("specToDraft", () => {
  it("round-trips every kind and field", () => {
    expect(republish(EVERY_FIELD)).toStrictEqual(EVERY_FIELD);
  });

  it("reads every field into the draft", () => {
    const draft = specToDraft(EVERY_FIELD);
    expect(draft.id).toBe("quote");
    expect(draft.trigger).toEqual({ fromDepartmentId: DEPT_SALES, event: "work.requested" });
    const [intake, assess, price, lines, approve] = draft.stages;
    expect(draft.stages.map((s) => s.id)).toEqual([
      "intake",
      "assess",
      "price",
      "lines",
      "approve",
    ]);
    expect(intake.handoff).toMatchObject({
      type: "project.kickoff",
      toDepartmentId: DEPT_OPS,
      gate: "approval",
      payloadMap: { customer: "$.customer", budget_eur: "$.budget_eur" },
    });
    expect(assess).toMatchObject({
      kind: "agent",
      after: ["intake.completed"],
      joinAll: false,
      condition: "$.budget_eur > 1000",
    });
    expect(assess.agent).toMatchObject({ agentId: AGENT_A, retries: 2, timeoutMinutes: "30" });
    expect(assess.agent.fields[0]).toMatchObject({ type: "list", name: "positions" });
    expect(assess.agent.fields[0].itemFields.map((f) => f.name)).toEqual(["article", "qty"]);
    expect(assess.agent.fields[1]).toMatchObject({
      type: "choice",
      options: ["low", "high"],
      optionsText: "low, high",
    });
    expect(price.after).toEqual(["assess.completed", "assess.failed"]);
    expect(price.forEach).toMatchObject({
      items: "stages.assess.result.positions",
      itemsFromStart: false,
      retries: 1,
      timeoutMinutes: "10",
      maxTokensPerItem: "50000",
    });
    expect(lines).toMatchObject({ joinAll: true, after: ["intake.completed"] });
    expect(lines.forEach).toMatchObject({
      items: "lines",
      itemsFromStart: true,
      retries: 0,
      timeoutMinutes: "",
      maxTokensPerItem: "",
    });
    expect(approve.joinAll).toBe(true);
    expect(approve.approval).toMatchObject({
      departmentId: DEPT_OPS,
      title: "Approve the quote",
      detail: "Total {{stages.assess.result.risk}}",
      expiresAfterHours: 24,
    });
    expect(approve.repeat).toMatchObject({ backTo: "assess", when: "rejected", max: 2 });
    expect(flowProblems({ name: "quote", ...draft.trigger, stages: draft.stages }, t)).toEqual([]);
  });

  it("round-trips the seeded demo flows", () => {
    for (const spec of [QUOTE_TO_CASH_SPEC, CUSTOMER_ONBOARDING_SPEC]) {
      expect(republish(spec)).toStrictEqual(withDefaults(spec));
    }
  });

  it("keeps fields the draft does not model", () => {
    const spec: Spec = {
      ...EVERY_FIELD,
      description: "Kept at the top",
      trigger: { ...(EVERY_FIELD.trigger as Spec), filter: { region: "EU" } },
      stages: (EVERY_FIELD.stages as Spec[]).map((s) => {
        const key = s.kind as string;
        const repeat = s.repeat ? { repeat: { ...(s.repeat as Spec), cooldown: 5 } } : {};
        return {
          ...s,
          note: `on ${s.id}`,
          [key]: { ...(s[key] as Spec), future: [1, 2] },
          ...repeat,
        };
      }),
    };
    expect(republish(spec)).toStrictEqual(spec);
  });

  it("gives every stage a key that is unique and stable", () => {
    const keys = specToDraft(EVERY_FIELD).stages.map((s) => s.key);
    expect(new Set(keys).size).toBe(keys.length);
    expect(specToDraft(EVERY_FIELD).stages.map((s) => s.key)).toEqual(keys);
    expect(keys).not.toContain(newStageDraft("x").key);
  });

  it("keeps result field data the editor does not split or model", () => {
    const spec: Spec = {
      ...EVERY_FIELD,
      stages: (EVERY_FIELD.stages as Spec[]).map((s) => {
        if (s.id !== "assess") return s;
        const agent = s.agent as Spec;
        const [positions, , urgent] = agent.result_fields as Spec[];
        return {
          ...s,
          agent: {
            ...agent,
            result_fields: [
              {
                ...positions,
                hint: "one per line",
                item_fields: (positions.item_fields as Spec[]).map((f) => ({ ...f, min: 0 })),
              },
              { name: "risk", description: "", type: "choice", options: ["low, medium", "high"] },
              urgent,
            ],
          },
        };
      }),
    };
    expect(republish(spec)).toStrictEqual(spec);
  });

  it("round-trips a stage title and leaves an untitled stage without one", () => {
    const [first, ...others] = EVERY_FIELD.stages as Spec[];
    const titled: Spec = {
      ...EVERY_FIELD,
      stages: [{ ...first, title: "Anfrage prüfen" }, ...others],
    };
    expect(republish(titled)).toStrictEqual(titled);
    const draft = specToDraft(titled);
    expect(draft.stages[0].title).toBe("Anfrage prüfen");
    expect(draft.stages[0].extra).not.toHaveProperty("title");
    expect(draft.stages[1].title).toBe("");
    for (const stage of republish(EVERY_FIELD).stages as Spec[]) {
      expect(stage).not.toHaveProperty("title");
    }
  });

  it("publishes a trimmed title and leaves a blank one out", () => {
    const s = newStageDraft("hand");
    s.handoff = { ...s.handoff, toDepartmentId: DEPT_OPS };
    s.title = "  Hand over  ";
    const titled = buildFlowSpec({ id: "f", ...form([s]) }, "1.0.0");
    expect((titled.stages as Spec[])[0].title).toBe("Hand over");
    s.title = "   ";
    const blank = buildFlowSpec({ id: "f", ...form([s]) }, "1.0.0");
    expect((blank.stages as Spec[])[0]).not.toHaveProperty("title");
  });

  it("reads a result field without a description or name as empty ones", () => {
    // The server accepts such fields (a Copilot draft, an older spec).
    const spec: Spec = {
      id: "f",
      version: "1.0.0",
      trigger: { from_department_id: DEPT_SALES, event: "work.requested" },
      stages: [
        {
          id: "price",
          kind: "agent",
          agent: {
            agent_id: AGENT_A,
            instruction: "Price it",
            result_fields: [
              { name: "x", type: "number" },
              { description: 5, type: "list", item_fields: [{ name: "y" }] },
              null,
            ],
          },
        },
      ],
    };
    const fields = specToDraft(spec).stages[0].agent.fields;
    expect(fields.map((f) => [f.name, f.description, f.type])).toEqual([
      ["x", "", "number"],
      ["", "", "list"],
      ["", "", "string"],
    ]);
    expect(fields[1].itemFields.map((f) => [f.name, f.description, f.type])).toEqual([
      ["y", "", "string"],
    ]);
    const published = republish(spec).stages as Spec[];
    expect((published[0].agent as Spec).result_fields).toEqual([
      { name: "x", description: "", type: "number" },
      {
        name: "",
        description: "",
        type: "list",
        item_fields: [{ name: "y", description: "", type: "string" }],
      },
      { name: "", description: "", type: "string" },
    ]);
  });

  it("publishes the version it is given", () => {
    expect(republish({ ...EVERY_FIELD, version: "2.0.7" }).version).toBe("2.0.7");
  });

  it("leaves an empty payload map out", () => {
    const s = newStageDraft("hand");
    s.handoff = { ...s.handoff, toDepartmentId: DEPT_OPS };
    const spec = buildFlowSpec({ id: "f", ...form([s]) }, "1.0.0");
    expect((spec.stages as Spec[])[0].handoff).not.toHaveProperty("payload_map");
  });
});

describe("displayName", () => {
  it("shows the title, or the id without one", () => {
    const s = newStageDraft("check-request");
    expect(displayName(s)).toBe("check-request");
    s.title = "Anfrage prüfen";
    expect(displayName(s)).toBe("Anfrage prüfen");
    s.title = "   ";
    expect(displayName(s)).toBe("check-request");
  });
});

describe("slugifyStageId", () => {
  it("lowercases and turns everything else into single dashes", () => {
    expect(slugifyStageId("Check the Request!", [])).toBe("check-the-request");
    expect(slugifyStageId("  --Send  offer_v2--  ", [])).toBe("send-offer_v2");
    expect(slugifyStageId("A / B & C", [])).toBe("a-b-c");
  });

  it("spells out umlauts and ß", () => {
    expect(slugifyStageId("Anfrage prüfen", [])).toBe("anfrage-pruefen");
    expect(slugifyStageId("Größe ändern", [])).toBe("groesse-aendern");
    expect(slugifyStageId("ÄÖÜ öffnen", [])).toBe("aeoeue-oeffnen");
  });

  it("numbers a taken id", () => {
    expect(slugifyStageId("Review", ["review"])).toBe("review-2");
    expect(slugifyStageId("Review", new Set(["review", "review-2"]))).toBe("review-3");
  });

  it("caps a long title's id at 48 characters, suffix included", () => {
    const long = "Check every incoming request against the open contracts first";
    const id = slugifyStageId(long, []);
    expect(id).toBe("check-every-incoming-request-against-the-open-co");
    expect(id.length).toBeLessThanOrEqual(MAX_SLUG_LENGTH);
    // Cut right after a word: no dash is left at the end.
    expect(slugifyStageId(`${"a".repeat(47)} b`, [])).toBe("a".repeat(47));
    const numbered = slugifyStageId(long, [id]);
    expect(numbered.length).toBeLessThanOrEqual(MAX_SLUG_LENGTH);
    expect(numbered).toMatch(/[^-]-2$/);
    expect(numbered).not.toBe(id);
  });

  it("falls back to stage for an empty result", () => {
    expect(slugifyStageId("", [])).toBe("stage");
    expect(slugifyStageId("!!! ???", [])).toBe("stage");
    expect(slugifyStageId("", ["stage"])).toBe("stage-2");
  });

  it("always gives an id the server accepts", () => {
    for (const title of ["Été à Paris", "日本", "a.b.c", "x".repeat(3)]) {
      expect(slugifyStageId(title, [])).toMatch(STAGE_ID);
    }
  });
});

describe("flowProblemList", () => {
  it("asks for the flow's name and department", () => {
    const list = flowProblemList({ ...form([assessStage()]), name: "" }, t);
    expect(list[0]).toMatchObject({
      stageKey: null,
      message: "Name the flow and pick its department.",
    });
    const de = flowProblemList({ ...form([assessStage()]), name: "" }, (_en, de) => de);
    expect(de[0].message).toBe("Gib dem Flow einen Namen und wähle seine Abteilung.");
  });

  it("names the stage each problem belongs to", () => {
    const ok = assessStage();
    const noAgent = newStageDraft("route");
    noAgent.kind = "agent";
    noAgent.after = ["assess.completed"];
    const badRepeat = newStageDraft("check");
    badRepeat.kind = "approval";
    badRepeat.approval = { ...badRepeat.approval, departmentId: "d-1", title: "Check" };
    badRepeat.repeat = { backTo: "nowhere", when: "rejected", max: 2 };
    const f = { ...form([ok, noAgent, badRepeat]), name: "" };
    const list = flowProblemList(f, t);
    expect(list[0].stageKey).toBeNull();
    const keyed = (key: string) => list.filter((p) => p.stageKey === key).map((p) => p.message);
    expect(keyed(ok.key)).toEqual([]);
    expect(keyed(noAgent.key).slice(0, 2)).toEqual([
      "route: pick an agent.",
      "route: write the instruction.",
    ]);
    expect(keyed(badRepeat.key)[0]).toMatch(/^check: go back only/);
  });
});

describe("stage references", () => {
  /** assess (agent), then an approval `check` whose detail reads `detail`
   *  and whose condition is `condition`. */
  function check(detail: string, condition = ""): StageDraft {
    const c = newStageDraft("check");
    c.kind = "approval";
    c.after = ["assess.completed"];
    c.condition = condition;
    c.approval = { ...c.approval, departmentId: "d-ops", title: "Check", detail };
    return c;
  }
  const problems = (stages: StageDraft[]) => flowProblemList(form(stages), t);

  it("accepts a reference to a result field of an agent or for-each stage", () => {
    const stages = [
      assessStage(),
      forEachStage(),
      check(
        "{{stages.assess.result.summary}}: {{stages.price.result.done}} {{customer}}",
        "$.stages.price.result.failed == 0",
      ),
    ];
    stages[2].after = ["price.completed"];
    expect(problems(stages)).toEqual([]);
  });

  it("shows a deleted stage that is still referenced, on the stage that reads it", () => {
    const c = check("{{stages.assess.result.summary}}");
    c.after = [];
    const list = problems([c]);
    expect(list).toEqual([
      {
        stageKey: c.key,
        fieldKey: "approvalDetail",
        message:
          "check: {{stages.assess.result.summary}} reads stage 'assess', which does not exist.",
        inline: "{{stages.assess.result.summary}} reads stage 'assess', which does not exist.",
      },
    ]);
  });

  it("shows a renamed result field", () => {
    const a = assessStage();
    a.agent.fields = [a.agent.fields[0], field("overview")];
    expect(problems([a, check("{{stages.assess.result.summary}}")])).toEqual([
      {
        stageKey: expect.any(String),
        fieldKey: "approvalDetail",
        message:
          "check: {{stages.assess.result.summary}} reads stage 'assess', which has no result field 'summary'.",
        inline:
          "{{stages.assess.result.summary}} reads stage 'assess', which has no result field 'summary'.",
      },
    ]);
  });

  it("shows a stage whose kind changed to one with no results", () => {
    const a = assessStage();
    a.kind = "approval";
    a.approval = { ...a.approval, departmentId: "d-ops", title: "Assess" };
    const c = check("Hello", "$.stages.assess.result.summary == done");
    c.after = ["assess.approved"];
    expect(problems([a, c]).map((p) => p.message)).toEqual([
      "check: the condition '$.stages.assess.result.summary == done' reads stage 'assess', which is no agent or for-each stage.",
    ]);
  });

  it("reads the instructions of agent and for-each stages too", () => {
    const fe = forEachStage({ instruction: "{{item.article}} {{stages.assess.result.gone}}" });
    const later = newStageDraft("later");
    later.kind = "agent";
    later.agent = { ...later.agent, agentId: "a-1", instruction: "{{stages.price.rows}}" };
    later.agent.fields = [field("note")];
    const list = problems([assessStage(), fe, later]).map((p) => p.message);
    expect(list).toEqual([
      "price: {{stages.assess.result.gone}} reads stage 'assess', which has no result field 'gone'.",
      "later: {{stages.price.rows}} must look like {{stages.<stage>.result.<field>}}.",
    ]);
  });

  it("refuses a condition that is not <path> <operator> <value>", () => {
    const messages = (condition: string) =>
      problems([assessStage(), check("", condition)]).map((p) => p.message);
    expect(messages("$.stages.assess.result.summary")).toEqual([
      "check: the condition '$.stages.assess.result.summary' must look like $.<path> <operator> <value>.",
    ]);
    expect(messages("$.amount => 3")[0]).toContain("unknown operator '=>'");
    expect(messages("amount > 3")[0]).toContain("the path must start with '$.'");
    expect(messages("$.amount > two words")[0]).toContain("the value must be");
    expect(messages("$.amount > $.limit")[0]).toContain("the value must be");
    expect(messages("$.region == 'two words'")).toEqual([]);
    expect(messages("$.stages.gone.result.x > 1")).toEqual([
      "check: the condition '$.stages.gone.result.x > 1' reads stage 'gone', which does not exist.",
    ]);
  });

  it("finds no problem in the seeded demo flows or a flow with every field", () => {
    // Customer onboarding hands off within its own department: the server
    // takes that, so the editor does too.
    for (const spec of [QUOTE_TO_CASH_SPEC, CUSTOMER_ONBOARDING_SPEC, EVERY_FIELD]) {
      const draft = specToDraft(spec);
      expect(
        flowProblemList({ name: draft.id, ...draft.trigger, stages: draft.stages }, t),
      ).toEqual([]);
    }
  });

  it("caps the stages at what the canvas layout holds", () => {
    const stages = Array.from({ length: 201 }, (_, i) => {
      const s = newStageDraft(`s${i}`);
      s.handoff = { ...s.handoff, toDepartmentId: "d-ops" };
      return s;
    });
    expect(problems(stages)).toEqual([
      { stageKey: null, message: "A flow can have at most 200 stages on the canvas." },
    ]);
    expect(problems(stages.slice(0, 200))).toEqual([]);
  });
});

describe("payload map problems", () => {
  /** assess (agent), then a handoff `send` whose payload map is `map`. */
  function send(map: Record<string, string>, after: string[] = ["assess.completed"]) {
    const h = newStageDraft("send");
    h.handoff = { ...h.handoff, toDepartmentId: "d-ops", payloadMap: map };
    h.after = after;
    return flowProblems(form([assessStage(), h]), t);
  }

  it("accepts start data and a stage that ran before", () => {
    expect(send({ customer: "$.customer", sum: "$.stages.assess.result.summary" })).toEqual([]);
  });

  it("refuses an empty source, a stage that is not there, and one that does not run before", () => {
    expect(send({ customer: " " })).toEqual(["send: payload field 'customer' has no source."]);
    expect(send({ sum: "$.stages.gone.result.x" })).toEqual([
      "send: payload field 'sum' reads stage 'gone', which does not exist.",
    ]);
    expect(send({ sum: "$.stages.assess.result.summary" }, [])).toEqual([
      "send: payload field 'sum' reads stage 'assess'; let this stage wait for it (Starts after).",
    ]);
  });
});

describe("nextVersion", () => {
  it("bumps the patch of x.y.z", () => {
    expect(nextVersion("1.0.0", 1)).toBe("1.0.1");
    expect(nextVersion("1.2.9", 4)).toBe("1.2.10");
  });

  it("falls back to 1.0.<versions + 1> for any other version", () => {
    expect(nextVersion("1.0", 1)).toBe("1.0.2");
    expect(nextVersion("v2", 3)).toBe("1.0.4");
  });

  it("starts a new flow at 1.0.0", () => {
    expect(nextVersion(null, 0)).toBe("1.0.0");
  });
});

describe("handoff types", () => {
  /** A handoff stage to operations of `type`. */
  function handoff(type: string): StageDraft {
    const s = newStageDraft("handover");
    s.handoff = { ...s.handoff, type, toDepartmentId: "d-ops" };
    return s;
  }
  const messages = (type: string, handoffTypes?: ReadonlySet<string> | null) =>
    flowProblemList(form([handoff(type)]), t, { handoffTypes }).map((p) => p.message);

  it("flags a type that is not registered, on its stage", () => {
    const list = flowProblemList(form([handoff("kunde.onboarding")]), t, {
      handoffTypes: new Set(["it.access"]),
    });
    expect(list).toEqual([
      {
        stageKey: expect.any(String),
        fieldKey: "handoffType",
        message:
          "handover: the handoff type 'kunde.onboarding' is not registered; pick one that is.",
        inline: "The handoff type 'kunde.onboarding' is not registered; pick one that is.",
      },
    ]);
  });

  it("accepts a registered type", () => {
    expect(messages("it.access", new Set(["it.access"]))).toEqual([]);
  });

  it("says nothing about the type while the types are not loaded", () => {
    expect(messages("kunde.onboarding")).toEqual([]);
    expect(messages("kunde.onboarding", null)).toEqual([]);
  });

  it("asks for a type before checking it", () => {
    expect(messages("", new Set(["it.access"]))).toEqual([
      "handover: pick the department and the handoff type.",
    ]);
  });
});

describe("slugifyStageId accents", () => {
  it("drops accents after spelling out umlauts", () => {
    expect(slugifyStageId("Été à Paris", [])).toBe("ete-a-paris");
    expect(slugifyStageId("Ärger über Façade", [])).toBe("aerger-ueber-facade");
    // Decomposed umlauts are umlauts too.
    expect(slugifyStageId("Ärger", [])).toBe("aerger");
  });
});

describe("problems by field", () => {
  const byField = (stages: StageDraft[], key: string) =>
    flowProblemList(form(stages), t)
      .filter((p) => p.stageKey === key)
      .map((p) => [p.fieldKey, p.message]);

  it("names the stage by its title, or its id without one", () => {
    const s = newStageDraft("route");
    s.kind = "agent";
    expect(byField([s], s.key)[0]).toEqual(["agent", "route: pick an agent."]);
    s.title = "Route the lead";
    expect(byField([s], s.key)[0]).toEqual(["agent", "Route the lead: pick an agent."]);
    expect(flowProblemList(form([s]), t)[0].inline).toBe("Pick an agent.");
  });

  it("keys each problem by the field to fix", () => {
    const agent = newStageDraft("a");
    agent.kind = "agent";
    agent.agent = { ...agent.agent, retries: 7, timeoutMinutes: "0", fields: [field("")] };
    agent.condition = "$.x >";
    agent.title = "x".repeat(81);
    expect(byField([agent], agent.key).map(([k]) => k)).toEqual([
      "title",
      "condition",
      "agent",
      "instruction",
      "fields",
      "retries",
      "timeout",
    ]);

    const fe = forEachStage({ items: "", maxTokensPerItem: "5", agentId: "", instruction: "" });
    fe.after = [];
    expect(byField([fe], fe.key).map(([k]) => k)).toEqual([
      "agent",
      "instruction",
      "items",
      "maxTokens",
    ]);

    const approval = newStageDraft("ok");
    approval.kind = "approval";
    approval.approval = { ...approval.approval, departmentId: "d", expiresAfterHours: 0 };
    approval.approval.detail = "{{item}}";
    expect(byField([approval], approval.key).map(([k]) => k)).toEqual([
      "approvalDetail",
      "approvalTitle",
      "expires",
    ]);

    const handoff = newStageDraft("h!");
    handoff.handoff = { ...handoff.handoff, type: "", payloadMap: { sum: "" } };
    expect(byField([handoff], handoff.key).map(([k]) => k)).toEqual([
      "id",
      "toDepartment",
      "payload",
    ]);

    const stages = offerStages();
    stages[1].repeat = { ...stages[1].repeat!, max: 9 };
    expect(byField(stages, stages[1].key)).toEqual([["repeat", "finance: go back 1 to 5 times."]]);
  });

  it("keys the flow's own problem by its first missing field", () => {
    const list = (over: object) =>
      flowProblemList({ ...form([assessStage()]), ...over }, t).map((p) => p.fieldKey);
    expect(list({ name: "" })).toEqual(["flowId"]);
    expect(list({ fromDepartmentId: "" })).toEqual(["fromDepartment"]);
  });
});

describe("the condition grammar", () => {
  // Every form `_check_condition` and `_is_literal` take: each operator,
  // numbers, bare words, double and single quoted texts (a quote of the
  // other kind inside), and the empty text.
  const accepted = [
    "$.budget_eur > 5000",
    "$.budget_eur < -2.5",
    "$.budget_eur >= 1e3",
    "$.budget_eur <= .5",
    '$.region == "EU"',
    "$.region != 'two words'",
    '$.note == "it\'s"',
    "$.note == 'say \"hi\"'",
    '$.note == ""',
    "$.status == done",
    "$.stages.rate.result.amount > 5000",
    "$.stages.fe.result.failed == 0",
  ];

  it("round-trips every form the server accepts", () => {
    for (const c of accepted) {
      const parts = parseCondition(c);
      expect(parts, c).not.toBeNull();
      expect(serializeCondition(parts!), c).toBe(c);
      expect(builderCondition(c), c).toEqual(parts);
    }
    expect(parseCondition('$.region == "EU"')).toEqual({
      path: "region",
      op: "==",
      value: "EU",
      quote: '"',
    });
    expect(parseCondition("$.stages.rate.result.amount > 5000")).toEqual({
      path: "stages.rate.result.amount",
      op: ">",
      value: "5000",
      quote: "",
    });
  });

  it("agrees with the problems on what is a condition", () => {
    for (const c of accepted.filter((c) => !c.includes("stages."))) {
      expect(
        flowProblemList(form([check(c)]), t).filter((p) => p.fieldKey === "condition"),
        c,
      ).toEqual([]);
    }
  });

  it("refuses what the server refuses", () => {
    for (const c of [
      "",
      "$.a",
      "$.a >",
      "$.a => 3",
      "$.a = 3",
      "a > 3",
      "$. > 3",
      "$.a > two words",
      "$.a > $.b",
      "$.a > 'open",
      "$.a > 'x'y'",
      '$.a > "x"y"',
      "$.a > it's",
    ]) {
      expect(parseCondition(c), c).toBeNull();
      expect(builderCondition(c), c).toBeNull();
    }
  });

  it("leaves a condition it would write differently to the text", () => {
    for (const c of ["$.a  >  3", " $.a > 3", "$.a > 3 ", "$.a\t>\t3"]) {
      expect(parseCondition(c), c).not.toBeNull();
      expect(builderCondition(c), c).toBeNull();
    }
    expect(serializeCondition(parseCondition("$.a  >  3")!)).toBe("$.a > 3");
  });

  it("writes a value as a number, or as a quoted text", () => {
    const at = { path: "x", op: "==" };
    expect(conditionWithValue({ ...at, value: "", quote: '"' }, "5000")).toBe("$.x == 5000");
    expect(conditionWithValue({ ...at, value: "", quote: '"' }, "-1.5")).toBe("$.x == -1.5");
    expect(conditionWithValue({ ...at, value: "1", quote: "" }, "EU")).toBe('$.x == "EU"');
    expect(conditionWithValue({ ...at, value: "a", quote: "'" }, "two words")).toBe(
      "$.x == 'two words'",
    );
    expect(conditionWithValue({ ...at, value: "", quote: "'" }, "it's")).toBe('$.x == "it\'s"');
    expect(conditionWithValue({ ...at, value: "", quote: '"' }, 'say "hi"')).toBe(
      "$.x == 'say \"hi\"'",
    );
    // A comparison loaded as text stays one.
    expect(conditionWithValue({ ...at, value: "EU", quote: "'" }, "5000", { asText: true })).toBe(
      "$.x == '5000'",
    );
    // Both quotes: no literal holds it.
    expect(conditionWithValue({ ...at, value: "", quote: '"' }, `it's "x"`)).toBeNull();
  });

  /** An approval waiting for nothing, with condition `c`. */
  function check(c: string): StageDraft {
    const s = newStageDraft("check");
    s.kind = "approval";
    s.condition = c;
    s.approval = { ...s.approval, departmentId: "d-ops", title: "Check" };
    return s;
  }
});
