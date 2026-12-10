import { describe, expect, it } from "vitest";

import {
  buildFlowSpec,
  flowProblems,
  itemPlaceholders,
  inRoundSet,
  listSources,
  newRepeatDraft,
  newStageDraft,
  publishedAfter,
  repeatBackToOptions,
  repeatWhenOptions,
  roundSet,
  resultPlaceholders,
  type StageDraft,
} from "@/components/flows/flow-draft";
import { emptyResultField, type ResultFieldDraft } from "@/lib/result-fields";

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

describe("for-each authoring", () => {
  it("publishes a for-each stage with its items, retries and time limit", () => {
    const stages = [assessStage(), forEachStage({ retries: 2, timeoutMinutes: "30" })];
    const spec = buildFlowSpec({ id: "quote", ...form(stages) });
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
    const spec = buildFlowSpec({ id: "quote", ...form([s]) });
    const body = (spec.stages as { for_each: Record<string, unknown> }[])[0].for_each;
    expect(body.items).toBe("lines");
    expect(body).not.toHaveProperty("retries");
    expect(body).not.toHaveProperty("timeout_minutes");
  });

  it("gives an agent stage retries and a time limit per attempt", () => {
    const a = assessStage();
    a.agent.retries = 1;
    a.agent.timeoutMinutes = "15";
    const spec = buildFlowSpec({ id: "quote", ...form([a]) });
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
      expect.stringContaining("not its rows"),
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

  it("publishes tokens per item only when set, and refuses them out of range", () => {
    const set = forEachStage({ maxTokensPerItem: "250000" });
    const spec = buildFlowSpec({ id: "quote", ...form([assessStage(), set]) });
    const body = (spec.stages as { for_each: Record<string, unknown> }[])[1].for_each;
    expect(body.max_tokens_per_item).toBe(250_000);
    const unset = buildFlowSpec({ id: "quote", ...form([assessStage(), forEachStage()]) });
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
    const spec = buildFlowSpec({ id: "offer", ...form(stages) });
    const out = spec.stages as Record<string, unknown>[];
    expect(out[1].repeat).toEqual({ back_to: "draft", when: "rejected", max: 2 });
    for (const i of [0, 2, 3]) expect(out[i]).not.toHaveProperty("repeat");
    expect(flowProblems(form(stages), t)).toEqual([]);
  });

  it("refuses a rule going back to a stage that does not run before it", () => {
    const stages = offerStages();
    stages[1].repeat = { backTo: "audit", when: "rejected", max: 2 };
    expect(flowProblems(form(stages), t)).toEqual([
      "Stage 2: go back only to a stage this one waits for (Starts after), directly or through others.",
    ]);
  });

  it("refuses an outcome the stage cannot end with and a max outside 1 to 5", () => {
    const stages = offerStages();
    stages[1].repeat = { backTo: "draft", when: "skipped", max: 6 };
    expect(flowProblems(form(stages), t)).toEqual([
      "Stage 2: go back on one of its outcomes (approved, rejected).",
      "Stage 2: go back 1 to 5 times.",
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
      "Stage 1: {{repeat.why}} -- a stage that can repeat reads {{repeat.reason}}, {{repeat.round}} or {{repeat.previous}}.",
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
    const spec = buildFlowSpec({ id: "offer", ...form(stages) });
    expect((spec.stages as Record<string, unknown>[])[1]).not.toHaveProperty("after");
    expect(flowProblems(form(stages), t)).toEqual([
      "Stage 2: go back only to a stage this one waits for (Starts after), directly or through others.",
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
