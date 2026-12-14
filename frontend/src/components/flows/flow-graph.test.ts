import { describe, expect, it } from "vitest";

import {
  buildFlowSpec,
  displayName,
  newStageDraft,
  specToDraft,
  type StageDraft,
} from "@/components/flows/flow-draft";
import {
  NODE_HEIGHT,
  NODE_WIDTH,
  addStage,
  autoLayout,
  connect,
  createHistory,
  disconnect,
  draftToGraph,
  freeSpot,
  graphEdges,
  isValidLink,
  link,
  normalizeDraft,
  isValidConnection,
  pushHistory,
  redoHistory,
  refusalMessage,
  removeStage,
  renameStage,
  runToDraft,
  setJoin,
  topoSort,
  undoHistory,
  type ConnectRefusal,
} from "@/components/flows/flow-graph";
import type { FlowStageDTO, FlowStageKind } from "@/lib/hooks";

type Spec = Record<string, unknown>;
type Draft = { stages: StageDraft[] };

const t = (en: string) => en;

function stage(id: string, kind: FlowStageKind = "handoff", after: string[] = []): StageDraft {
  const s = newStageDraft(id);
  s.kind = kind;
  s.after = after;
  return s;
}

const ids = (d: Draft) => d.stages.map((s) => s.id);
const byId = (d: Draft, id: string) => d.stages.find((s) => s.id === id)!;

function ok(result: { draft: Draft } | { refusal: ConnectRefusal }): Draft {
  if ("refusal" in result) throw new Error(`refused: ${result.refusal}`);
  return result.draft;
}

/** The `after` / `after_all` of every published stage, by id. */
function publishedEdges(d: Draft): Record<string, unknown> {
  const spec = buildFlowSpec(
    { id: "f", event: "e", fromDepartmentId: "d", stages: d.stages },
    "1.0.0",
  );
  return Object.fromEntries(
    (spec.stages as Spec[]).map((s) => [s.id, s.after ?? s.after_all ?? null]),
  );
}

describe("connect", () => {
  it("test_late_created_target_keeps_its_edge", () => {
    // B exists first; A is created after it (later in the array).
    let draft: Draft = { stages: [stage("b")] };
    const added = addStage(draft, "agent");
    draft = added.draft;
    const a = draft.stages.find((s) => s.key === added.key)!;
    const bKey = byId(draft, "b").key;
    // A, created later, becomes B's predecessor: the array must re-sort.
    draft = ok(connect(draft, a.key, "completed", bKey));
    expect(ids(draft)).toEqual([a.id, "b"]);
    expect(publishedEdges(draft)).toEqual({ [a.id]: null, b: `${a.id}.completed` });
    // And the other direction (B -> late-created C) publishes too.
    const c = addStage(draft, "approval");
    draft = ok(connect(c.draft, bKey, "rejected", c.key));
    expect(publishedEdges(draft)).toMatchObject({ b: `${a.id}.completed` });
    expect(publishedEdges(draft)[byId(draft, ids(draft)[2]).id]).toBe("b.rejected");
  });

  it("adds to an existing target's after rather than replacing it", () => {
    let draft: Draft = { stages: [stage("a"), stage("b"), stage("c", "handoff", ["a.completed"])] };
    draft = ok(connect(draft, draft.stages[1].key, "rejected", draft.stages[2].key));
    expect(byId(draft, "c").after).toEqual(["a.completed", "b.rejected"]);
  });

  it("refuses a cycle, directly or through others", () => {
    const draft: Draft = {
      stages: [
        stage("a"),
        stage("b", "handoff", ["a.completed"]),
        stage("c", "handoff", ["b.completed"]),
      ],
    };
    const [a, b, c] = draft.stages;
    expect(connect(draft, b.key, "completed", a.key)).toEqual({ refusal: "cycle" });
    expect(connect(draft, c.key, "skipped", a.key)).toEqual({ refusal: "cycle" });
    expect(
      isValidConnection(draft, { source: c.key, sourceHandle: "completed", target: a.key }),
    ).toBe(false);
  });

  it("refuses a connection that makes two repeats share a stage", () => {
    const b = stage("b", "approval", ["a.completed"]);
    b.repeat = { backTo: "a", when: "rejected", max: 2 };
    const d = stage("d", "approval", ["c.completed"]);
    d.repeat = { backTo: "c", when: "rejected", max: 2 };
    const draft: Draft = { stages: [stage("a"), b, stage("c"), d] };
    const [a, , c] = draft.stages;
    // d would wait for a too: both repeats would run d again.
    expect(connect(draft, a.key, "completed", d.key)).toEqual({ refusal: "repeat_overlap" });
    expect(connect(draft, a.key, "completed", c.key)).toEqual({ refusal: "repeat_overlap" });
    expect(
      isValidConnection(draft, { source: a.key, sourceHandle: "completed", target: c.key }),
    ).toBe(false);
    // Outside both round sets is fine.
    const e = addStage(draft, "handoff");
    expect("draft" in connect(e.draft, b.key, "approved", e.key)).toBe(true);
  });

  it("refuses a self-loop", () => {
    const draft: Draft = { stages: [stage("a")] };
    const key = draft.stages[0].key;
    expect(connect(draft, key, "completed", key)).toEqual({ refusal: "self" });
  });

  it("refuses an outcome the source's kind does not have", () => {
    const draft: Draft = { stages: [stage("a", "agent"), stage("b")] };
    const [a, b] = draft.stages;
    expect(connect(draft, a.key, "approved", b.key)).toEqual({ refusal: "outcome" });
    expect(connect(draft, a.key, "rejected", b.key)).toEqual({ refusal: "outcome" });
    expect(isValidConnection(draft, { source: a.key, sourceHandle: "failed", target: b.key })).toBe(
      true,
    );
  });

  it("refuses unknown stages, a source without a valid id and a duplicate edge", () => {
    const draft: Draft = {
      stages: [stage("a"), stage("b", "handoff", ["a.completed"]), stage("")],
    };
    const [a, b, blank] = draft.stages;
    expect(connect(draft, "nope", "completed", b.key)).toEqual({ refusal: "unknown" });
    expect(connect(draft, blank.key, "completed", b.key)).toEqual({ refusal: "source_id" });
    expect(connect(draft, a.key, "completed", b.key)).toEqual({ refusal: "exists" });
  });

  it("explains every refusal in words", () => {
    const codes = [
      "unknown",
      "self",
      "outcome",
      "source_id",
      "exists",
      "cycle",
      "repeat_overlap",
      "repeat_removed",
      "id_taken",
    ] as const;
    const de = (_en: string, de: string) => de;
    for (const code of codes) {
      expect(refusalMessage(code, t)).toMatch(/\w{3}/);
      expect(refusalMessage(code, de)).not.toBe(refusalMessage(code, t));
    }
  });
});

describe("disconnect", () => {
  it("removes a repeat rule whose path back it cuts, with a notice", () => {
    const rule = stage("c", "approval", ["b.completed"]);
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const draft: Draft = { stages: [stage("a"), stage("b", "handoff", ["a.completed"]), rule] };
    const cut = graphEdges(draft.stages).find((e) => e.target === draft.stages[1].key)!;
    const result = disconnect(draft, cut.id);
    expect(result.notice).toBe("repeat_removed");
    expect(byId(result.draft, "c").repeat).toBeNull();
    expect(byId(result.draft, "b").after).toEqual([]);
  });

  it("keeps a repeat rule that still has a path back", () => {
    const rule = stage("c", "approval", ["b.completed", "a.completed"]);
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const draft: Draft = { stages: [stage("a"), stage("b", "handoff", ["a.completed"]), rule] };
    const cut = graphEdges(draft.stages).find((e) => e.target === draft.stages[1].key)!;
    const result = disconnect(draft, cut.id);
    expect(result.notice).toBeUndefined();
    expect(byId(result.draft, "c").repeat?.backTo).toBe("a");
  });

  it("removes one edge and keeps the rest", () => {
    let draft: Draft = {
      stages: [stage("a"), stage("b"), stage("c", "handoff", ["a.completed", "b.completed"])],
    };
    const edge = graphEdges(draft.stages).find(
      (e) => e.sourceHandle === "completed" && e.source === draft.stages[0].key,
    )!;
    const result = disconnect(draft, edge.id);
    expect(result.notice).toBeUndefined();
    draft = result.draft;
    expect(byId(draft, "c").after).toEqual(["b.completed"]);
  });

  it("removes a repeat rule through its edge", () => {
    const rule = stage("b", "approval", ["a.completed"]);
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const { draft, notice } = disconnect({ stages: [stage("a"), rule] }, `repeat:${rule.key}`);
    expect(notice).toBeUndefined();
    expect(byId(draft, "b").repeat).toBeNull();
  });
});

describe("removeStage", () => {
  it("drops the stage and every reference to it", () => {
    const rule = stage("c", "approval", ["b.completed"]);
    rule.repeat = { backTo: "b", when: "rejected", max: 2 };
    const draft: Draft = {
      stages: [
        stage("a"),
        stage("b", "handoff", ["a.completed"]),
        rule,
        stage("d", "handoff", ["a.completed", "b.rejected"]),
      ],
    };
    const { draft: next, notice } = removeStage(draft, draft.stages[1].key);
    expect(notice).toBe("repeat_removed");
    expect(ids(next)).toEqual(["a", "c", "d"]);
    expect(byId(next, "c").after).toEqual([]);
    expect(byId(next, "c").repeat).toBeNull();
    expect(byId(next, "d").after).toEqual(["a.completed"]);
    // The input is untouched (undo keeps the old snapshot).
    expect(byId(draft, "d").after).toEqual(["a.completed", "b.rejected"]);
  });

  it("drops a repeat rule whose path back it cuts, with a notice", () => {
    const rule = stage("c", "approval", ["b.completed"]);
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const draft: Draft = { stages: [stage("a"), stage("b", "handoff", ["a.completed"]), rule] };
    const { draft: next, notice } = removeStage(draft, draft.stages[1].key);
    expect(notice).toBe("repeat_removed");
    expect(byId(next, "c").repeat).toBeNull();
  });

  it("keeps a repeat rule with another path back, without a notice", () => {
    const rule = stage("c", "approval", ["b.completed", "a.completed"]);
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const draft: Draft = {
      stages: [stage("a"), stage("b", "handoff", ["a.completed"]), rule, stage("x")],
    };
    expect(removeStage(draft, draft.stages[1].key).notice).toBeUndefined();
    expect(byId(removeStage(draft, draft.stages[1].key).draft, "c").repeat?.backTo).toBe("a");
    expect(removeStage(draft, draft.stages[3].key).notice).toBeUndefined();
  });
});

describe("renameStage", () => {
  it("rewrites after entries and repeat rules", () => {
    const rule = stage("c", "approval", ["b.completed"]);
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const draft: Draft = {
      stages: [stage("a"), stage("b", "handoff", ["a.completed", "a.rejected"]), rule],
    };
    const next = ok(renameStage(draft, draft.stages[0].key, "intake"));
    expect(ids(next)).toEqual(["intake", "b", "c"]);
    expect(byId(next, "b").after).toEqual(["intake.completed", "intake.rejected"]);
    expect(byId(next, "c").repeat?.backTo).toBe("intake");
    expect(publishedEdges(next)).toEqual({
      intake: null,
      b: ["intake.completed", "intake.rejected"],
      c: "b.completed",
    });
  });

  it("rewrites placeholders, conditions, payload maps and for-each items naming it, nothing else", () => {
    const a = stage("a", "agent");
    const agent = stage("b", "agent", ["a.completed"]);
    agent.agent = {
      ...agent.agent,
      instruction:
        "Use {{stages.a.result.sum}}, {{ stages.a.result.n }} and {{stages.ab.result.x}}; stages.a.result stays",
    };
    agent.condition = "$.stages.a.result.sum > 1 and $.stages.ab.result.x == 2";
    const fe = stage("c", "for_each", ["a.completed"]);
    fe.forEach = {
      ...fe.forEach,
      items: "stages.a.result.lines",
      instruction: "Price {{item.sku}} for {{stages.a.result.customer}}",
    };
    const fromStart = stage("d", "for_each");
    fromStart.forEach = { ...fromStart.forEach, items: "a", itemsFromStart: true };
    const ap = stage("e", "approval", ["a.completed"]);
    ap.approval = {
      ...ap.approval,
      title: "Approve {{stages.a.result.sum}}",
      detail: "See {{stages.a.result.n}} ({{start.a}})",
    };
    const hand = stage("f", "handoff", ["a.completed"]);
    hand.handoff = {
      ...hand.handoff,
      payloadMap: {
        total: "$.stages.a.result.sum",
        other: "$.stages.ab.result.x",
        start: "$.a",
      },
    };
    const draft: Draft = { stages: [a, agent, fe, fromStart, ap, hand] };
    const next = ok(renameStage(draft, a.key, "assess"));
    expect(byId(next, "b").agent.instruction).toBe(
      "Use {{stages.assess.result.sum}}, {{ stages.assess.result.n }} and {{stages.ab.result.x}}; stages.a.result stays",
    );
    expect(byId(next, "b").condition).toBe(
      "$.stages.assess.result.sum > 1 and $.stages.ab.result.x == 2",
    );
    expect(byId(next, "c").forEach.items).toBe("stages.assess.result.lines");
    expect(byId(next, "c").forEach.instruction).toBe(
      "Price {{item.sku}} for {{stages.assess.result.customer}}",
    );
    expect(byId(next, "d").forEach.items).toBe("a");
    expect(byId(next, "e").approval.title).toBe("Approve {{stages.assess.result.sum}}");
    expect(byId(next, "e").approval.detail).toBe("See {{stages.assess.result.n}} ({{start.a}})");
    expect(byId(next, "f").handoff.payloadMap).toEqual({
      total: "$.stages.assess.result.sum",
      other: "$.stages.ab.result.x",
      start: "$.a",
    });
  });

  it("is left to flowProblemList when a stage is removed", () => {
    const agent = stage("b", "agent", ["a.completed"]);
    agent.condition = "$.stages.a.result.sum > 1";
    const draft: Draft = { stages: [stage("a", "agent"), agent] };
    expect(byId(removeStage(draft, draft.stages[0].key).draft, "b").condition).toBe(
      "$.stages.a.result.sum > 1",
    );
  });

  it("refuses an id another stage already has", () => {
    const draft: Draft = { stages: [stage("a"), stage("b", "handoff", ["a.completed"])] };
    expect(renameStage(draft, draft.stages[1].key, "a")).toEqual({ refusal: "id_taken" });
    expect(refusalMessage("id_taken", t)).toMatch(/already/);
  });
});

describe("normalizeDraft", () => {
  it("re-sorts after a rename gives a waited-for id to a later stage", () => {
    const draft: Draft = { stages: [stage("x", "handoff", ["ghost.completed"]), stage("a")] };
    const next = ok(renameStage(draft, draft.stages[1].key, "ghost"));
    expect(ids(next)).toEqual(["ghost", "x"]);
    expect(publishedEdges(next)).toEqual({ ghost: null, x: "ghost.completed" });
  });

  it("re-sorts after an inspector edit such as a kind change", () => {
    // `a` turns from agent into handoff: b's a.completed now publishes ...
    const a = stage("a", "agent");
    const stages = [stage("b", "handoff", ["a.rejected"]), a];
    expect(normalizeDraft(stages)).toBe(stages);
    const changed = stages.map((s) => (s.key === a.key ? { ...s, kind: "handoff" as const } : s));
    expect(normalizeDraft(changed).map((s) => s.id)).toEqual(["a", "b"]);
  });
});

describe("addStage and setJoin", () => {
  it("adds an unconnected stage of the kind with a free id", () => {
    const { draft, key } = addStage({ stages: [stage("stage-2")] }, "for_each");
    const added = draft.stages.find((s) => s.key === key)!;
    expect(added.kind).toBe("for_each");
    expect(added.after).toEqual([]);
    expect(ids(draft)).toEqual(["stage-2", added.id]);
    expect(added.id).not.toBe("stage-2");
  });

  it("switches a target between any-of and all-of", () => {
    const draft: Draft = {
      stages: [stage("a"), stage("b"), stage("c", "handoff", ["a.completed", "b.completed"])],
    };
    const next = setJoin(draft, draft.stages[2].key, true);
    expect(byId(next, "c").joinAll).toBe(true);
    expect(byId(draft, "c").joinAll).toBe(false);
  });
});

describe("link", () => {
  const chain = (): Draft => ({
    stages: [
      stage("a", "agent"),
      stage("b", "approval", ["a.completed"]),
      stage("c", "handoff", ["b.approved"]),
    ],
  });

  it("connects forward like connect", () => {
    const draft = chain();
    const [a, , c] = draft.stages;
    const result = link(draft, a.key, "failed", c.key);
    if ("refusal" in result) throw new Error(result.refusal);
    expect(result.repeat).toBe(false);
    expect(byId(result.draft, "c").after).toEqual(["b.approved", "a.failed"]);
  });

  it("makes a drop on a stage that runs before the source a repeat rule", () => {
    const draft = chain();
    const [a, b] = draft.stages;
    const result = link(draft, b.key, "rejected", a.key);
    if ("refusal" in result) throw new Error(result.refusal);
    expect(result.repeat).toBe(true);
    expect(byId(result.draft, "b").repeat).toEqual({ backTo: "a", when: "rejected", max: 3 });
    // No edge was added: a still waits for nothing.
    expect(byId(result.draft, "a").after).toEqual([]);
    expect(isValidLink(draft, { source: b.key, sourceHandle: "rejected", target: a.key })).toBe(
      true,
    );
  });

  it("replaces a stage's rule, keeping its max, and goes back through others", () => {
    const draft = chain();
    draft.stages[2].kind = "approval";
    draft.stages[2].repeat = { backTo: "b", when: "rejected", max: 5 };
    const [a, , c] = draft.stages;
    const result = link(draft, c.key, "approved", a.key);
    if ("refusal" in result) throw new Error(result.refusal);
    expect(byId(result.draft, "c").repeat).toEqual({ backTo: "a", when: "approved", max: 5 });
  });

  it("refuses going back on skipped, and a rule already there", () => {
    const draft = chain();
    const [a, b] = draft.stages;
    expect(link(draft, b.key, "skipped", a.key)).toEqual({ refusal: "repeat_skipped" });
    expect(isValidLink(draft, { source: b.key, sourceHandle: "skipped", target: a.key })).toBe(
      false,
    );
    draft.stages[1].repeat = { backTo: "a", when: "rejected", max: 3 };
    expect(link(draft, b.key, "rejected", a.key)).toEqual({ refusal: "exists" });
    expect(refusalMessage("repeat_skipped", t)).toMatch(/skipped/);
  });

  it("refuses a repeat that would share a stage with another", () => {
    const draft = chain();
    draft.stages[1].repeat = { backTo: "a", when: "rejected", max: 3 };
    draft.stages[2].kind = "approval";
    const [, , c] = draft.stages;
    expect(link(draft, c.key, "rejected", draft.stages[1].key)).toEqual({
      refusal: "repeat_overlap",
    });
  });

  it("still refuses what connect refuses", () => {
    const draft = chain();
    const [a] = draft.stages;
    expect(link(draft, a.key, "completed", a.key)).toEqual({ refusal: "self" });
    expect(link(draft, a.key, "approved", draft.stages[2].key)).toEqual({ refusal: "outcome" });
  });
});

describe("freeSpot below an anchor", () => {
  it("lands centred under the lowest node, one auto-layout row down", () => {
    const taken = [
      { x: 24, y: 24 },
      { x: 300, y: 24 + NODE_HEIGHT + 72 },
    ];
    expect(freeSpot(taken)).toEqual({ x: 300, y: 24 + 2 * (NODE_HEIGHT + 72) });
  });

  it("lands under the given anchor, and keeps going down past a taken row", () => {
    const taken = [
      { x: 24, y: 24 },
      { x: 24, y: 24 + NODE_HEIGHT + 72 },
      { x: 400, y: 600 },
    ];
    expect(freeSpot(taken, taken[0])).toEqual({ x: 24, y: 24 + 2 * (NODE_HEIGHT + 72) });
  });
});

describe("freeSpot", () => {
  it("starts top left on an empty canvas", () => {
    expect(freeSpot([])).toEqual({ x: 24, y: 24 });
  });

  it("finds a spot no node covers", () => {
    const taken = [
      { x: 24, y: 24 },
      { x: 30 + NODE_WIDTH + 48, y: 30 },
    ];
    const spot = freeSpot(taken);
    for (const p of taken) {
      const apart =
        spot.x >= p.x + NODE_WIDTH ||
        p.x >= spot.x + NODE_WIDTH ||
        spot.y >= p.y + NODE_HEIGHT ||
        p.y >= spot.y + NODE_HEIGHT;
      expect(apart).toBe(true);
    }
  });
});

describe("topoSort", () => {
  it("keeps an order that is already topological, connected or not", () => {
    const stages = [stage("x"), stage("a"), stage("b", "handoff", ["a.completed"]), stage("y")];
    expect(topoSort(stages).map((s) => s.id)).toEqual(["x", "a", "b", "y"]);
  });

  it("moves only what must move, keeping the rest in place", () => {
    const stages = [
      stage("x"),
      stage("b", "handoff", ["a.completed"]),
      stage("y"),
      stage("a"),
      stage("z"),
    ];
    expect(topoSort(stages).map((s) => s.id)).toEqual(["x", "y", "a", "b", "z"]);
  });

  it("reads edges by id, ignoring outcomes the kind lacks", () => {
    // `a` is an agent: a.rejected is no edge, so b need not move.
    const stages = [stage("b", "handoff", ["a.rejected"]), stage("a", "agent")];
    expect(topoSort(stages).map((s) => s.id)).toEqual(["b", "a"]);
  });

  it("keeps every stage even on a cycle", () => {
    const stages = [stage("a", "handoff", ["b.completed"]), stage("b", "handoff", ["a.completed"])];
    expect(
      topoSort(stages)
        .map((s) => s.id)
        .sort(),
    ).toEqual(["a", "b"]);
  });
});

describe("specToDraft order", () => {
  it("test_forward_reference_edge_survives_republish", () => {
    // A plugin spec may list a stage before the one it waits for.
    const spec: Spec = {
      id: "f",
      version: "1.0",
      trigger: { event: "e", from_department_id: "d" },
      stages: [
        {
          id: "late",
          kind: "handoff",
          after: "early.completed",
          handoff: { type: "t", to_department_id: "o", gate: "auto" },
        },
        {
          id: "early",
          kind: "handoff",
          handoff: { type: "t", to_department_id: "o", gate: "auto" },
        },
      ],
    };
    const draft = specToDraft(spec);
    expect(draft.stages.map((s) => s.id)).toEqual(["early", "late"]);
    const published = buildFlowSpec(
      {
        id: draft.id,
        event: draft.trigger.event,
        fromDepartmentId: draft.trigger.fromDepartmentId,
        stages: draft.stages,
        extra: draft.extra,
        triggerExtra: draft.triggerExtra,
      },
      "1.0.1",
    );
    const late = (published.stages as Spec[]).find((s) => s.id === "late")!;
    expect(late.after).toBe("early.completed");
  });
});

describe("buildFlowSpec and extra", () => {
  it("never lets extra add or override a modelled key", () => {
    const s = stage("b");
    s.extra = {
      after: "ghost.completed",
      after_all: ["x.completed"],
      condition: "1 > 0",
      repeat: { back_to: "a" },
      agent: {},
      note: "kept",
    };
    s.handoff = {
      ...s.handoff,
      toDepartmentId: "o",
      extra: { payload_map: { a: "$.b" }, gate: "approval", hint: "kept" },
    };
    const agent = stage("c", "agent");
    agent.agent = {
      ...agent.agent,
      extra: { retries: 3, timeout_minutes: 5, instruction: "x", memo: 1 },
    };
    const fe = stage("d", "for_each");
    fe.forEach = {
      ...fe.forEach,
      extra: { max_tokens_per_item: 9, retries: 2, items: "x", memo: 2 },
    };
    const ap = stage("e", "approval");
    ap.approval = { ...ap.approval, extra: { title: "x", expires_after_hours: 1, memo: 3 } };
    const rep = stage("g", "approval", ["e.approved"]);
    rep.repeat = {
      backTo: "e",
      when: "rejected",
      max: 2,
      extra: { back_to: "ghost", max: 5, memo: 4 },
    };
    const spec = buildFlowSpec(
      {
        id: "f",
        event: "e",
        fromDepartmentId: "d",
        stages: [stage("a"), s, agent, fe, ap, rep],
        extra: { id: "other", version: "9", trigger: {}, stages: [], note: "top" },
        triggerExtra: { event: "x", from_department_id: "y", note: "trig" },
      },
      "1.0.0",
    );
    expect(spec).toMatchObject({
      id: "f",
      version: "1.0.0",
      note: "top",
      trigger: { event: "e", from_department_id: "d", note: "trig" },
    });
    const [, b, c, d, e, g] = spec.stages as Spec[];
    expect(b).toStrictEqual({
      note: "kept",
      id: "b",
      kind: "handoff",
      handoff: { hint: "kept", type: "work_item", to_department_id: "o", gate: "auto" },
    });
    expect(c.agent).toStrictEqual({
      memo: 1,
      agent_id: "",
      instruction: "",
      result_fields: (c.agent as Spec).result_fields,
    });
    expect(d.for_each).not.toHaveProperty("max_tokens_per_item");
    expect(d.for_each).not.toHaveProperty("retries");
    expect(d.for_each).toMatchObject({ memo: 2, items: "" });
    expect(e.approval).toMatchObject({ memo: 3, title: "", expires_after_hours: 72 });
    expect(g.repeat).toStrictEqual({ memo: 4, back_to: "e", when: "rejected", max: 2 });
  });
});

describe("draftToGraph", () => {
  it("draws a node per stage and an edge per published after entry", () => {
    const draft: Draft = {
      stages: [stage("a"), stage("b", "agent", ["a.completed", "a.rejected"])],
    };
    const [a, b] = draft.stages;
    const { nodes, edges } = draftToGraph(draft, { a: { x: 5, y: 7 } });
    expect(nodes.map((n) => [n.id, n.stageId, n.kind])).toEqual([
      [a.key, "a", "handoff"],
      [b.key, "b", "agent"],
    ]);
    expect(nodes[0].position).toEqual({ x: 5, y: 7 });
    expect(nodes[1].position).toEqual(autoLayout(draft).b);
    expect(edges.map((e) => [e.source, e.sourceHandle, e.target, e.kind])).toEqual([
      [a.key, "completed", b.key, "after"],
      [a.key, "rejected", b.key, "after"],
    ]);
  });

  it("draws a repeat rule as its own edge back to its stage", () => {
    const rule = stage("b", "approval", ["a.completed"]);
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const draft: Draft = { stages: [stage("a"), rule] };
    const { edges } = draftToGraph(draft, null);
    expect(edges).toContainEqual({
      id: `repeat:${rule.key}`,
      source: rule.key,
      sourceHandle: "rejected",
      target: draft.stages[0].key,
      kind: "repeat",
    });
    expect(edges.filter((e) => e.kind === "after")).toHaveLength(1);
  });
});

describe("draftToGraph problems", () => {
  it("marks a repeat rule whose outcome the stage's kind lacks", () => {
    const rule = stage("b", "agent", ["a.completed"]);
    // Written as an approval, then switched to an agent: no 'rejected'.
    rule.repeat = { backTo: "a", when: "rejected", max: 2 };
    const { edges } = draftToGraph({ stages: [stage("a"), rule] }, null);
    const repeat = edges.find((e) => e.id === `repeat:${rule.key}`)!;
    expect(repeat.kind).toBe("repeat_invalid");
    expect(disconnect({ stages: [stage("a"), rule] }, repeat.id).draft.stages[1].repeat).toBeNull();
  });

  it("places stages sharing an id apart", () => {
    const draft: Draft = { stages: [stage("a"), stage("a"), stage("b")] };
    for (const layout of [null, { a: { x: 0, y: 0 } }]) {
      const [p, q] = draftToGraph(draft, layout).nodes.map((n) => n.position);
      expect(p).not.toEqual(q);
    }
  });
});

describe("autoLayout", () => {
  it("places every stage top to bottom without overlaps", () => {
    const draft: Draft = {
      stages: [
        stage("a"),
        stage("b", "handoff", ["a.completed"]),
        stage("c", "handoff", ["a.completed"]),
        stage("d", "handoff", ["b.completed", "c.completed"]),
        stage("e"),
        stage("f"),
      ],
    };
    const layout = autoLayout(draft);
    expect(Object.keys(layout).sort()).toEqual(["a", "b", "c", "d", "e", "f"]);
    expect(layout.b.y).toBeGreaterThan(layout.a.y);
    expect(layout.d.y).toBeGreaterThan(layout.b.y);
    const boxes = Object.values(layout);
    for (const [i, p] of boxes.entries()) {
      for (const q of boxes.slice(i + 1)) {
        const apart = Math.abs(p.x - q.x) >= NODE_WIDTH || Math.abs(p.y - q.y) >= NODE_HEIGHT;
        expect(apart).toBe(true);
      }
    }
  });
});

describe("history", () => {
  it("undoes and redoes snapshots, and a new edit clears redo", () => {
    let h = createHistory(1);
    h = pushHistory(h, 2);
    h = pushHistory(h, 3);
    h = undoHistory(h);
    expect(h.present).toBe(2);
    h = undoHistory(h);
    expect(h.present).toBe(1);
    expect(undoHistory(h)).toBe(h);
    h = redoHistory(h);
    expect(h.present).toBe(2);
    h = pushHistory(h, 9);
    expect(h.future).toEqual([]);
    expect(redoHistory(h)).toBe(h);
    expect(undoHistory(h).present).toBe(2);
  });

  it("keeps at most 100 steps and ignores an unchanged snapshot", () => {
    let h = createHistory(0);
    for (let i = 1; i <= 150; i++) h = pushHistory(h, i);
    expect(h.past).toHaveLength(100);
    expect(h.past[0]).toBe(50);
    expect(pushHistory(h, h.present)).toBe(h);
  });
});

describe("runToDraft", () => {
  const runStage = (over: Partial<FlowStageDTO>): FlowStageDTO => ({
    id: "s",
    kind: "handoff",
    status: "pending",
    agentId: null,
    gate: null,
    result: null,
    runId: null,
    approvalId: null,
    handoffId: null,
    error: null,
    after: null,
    afterAll: null,
    condition: null,
    firedAt: null,
    decision: null,
    decidedBy: null,
    decidedAt: null,
    decisionNote: null,
    ...over,
  });

  it("draws a run's own stages: kinds, waits, joins and repeats", () => {
    const stages = runToDraft([
      // Listed before the stage it waits for: sorted like a spec.
      runStage({
        id: "check",
        kind: "approval",
        afterAll: ["draft.completed", "price.completed"],
        repeat: { backTo: "draft", when: "rejected", max: 2 },
      }),
      runStage({ id: "draft", kind: "agent", agentId: "a1" }),
      runStage({ id: "price", kind: "for_each", agentId: "a2", after: "draft.completed" }),
    ]);
    expect(stages.map((s) => s.id)).toEqual(["draft", "price", "check"]);
    const [draft, price, check] = stages;
    expect(draft.agent.agentId).toBe("a1");
    expect(price.forEach.agentId).toBe("a2");
    expect(price.after).toEqual(["draft.completed"]);
    expect(check.joinAll).toBe(true);
    expect(check.after).toEqual(["draft.completed", "price.completed"]);
    expect(check.repeat).toEqual({ backTo: "draft", when: "rejected", max: 2 });
    const edges = graphEdges(stages).map((e) => [e.kind, e.sourceHandle]);
    expect(edges).toEqual([
      ["after", "completed"],
      ["after", "completed"],
      ["after", "completed"],
      ["repeat", "rejected"],
    ]);
  });

  it("keeps a stage's title, so a run node shows it", () => {
    const [titled, untitled] = runToDraft([
      runStage({ id: "draft", title: "Write the draft" }),
      runStage({ id: "check", after: "draft.completed" }),
    ]);
    expect(titled.title).toBe("Write the draft");
    expect(displayName(titled)).toBe("Write the draft");
    expect(untitled.title).toBe("");
    expect(displayName(untitled)).toBe("check");
  });

  it("keys a stage by its id, so a polled run keeps its nodes", () => {
    const stages = [runStage({ id: "a" }), runStage({ id: "b", after: "a.completed" })];
    expect(runToDraft(stages).map((s) => s.key)).toEqual(runToDraft(stages).map((s) => s.key));
  });

  it("reads an `after` list as waiting for any", () => {
    const [, , last] = runToDraft([
      runStage({ id: "a" }),
      runStage({ id: "b" }),
      runStage({ id: "c", after: ["a.completed", "b.rejected"] }),
    ]);
    expect(last.joinAll).toBe(false);
    expect(last.after).toEqual(["a.completed", "b.rejected"]);
  });
});
