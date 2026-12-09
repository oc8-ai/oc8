import { describe, expect, it } from "vitest";

import {
  buildFlowSpec,
  flowProblems,
  itemPlaceholders,
  listSources,
  newStageDraft,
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
