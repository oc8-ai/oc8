import { beforeEach, describe, expect, it } from "vitest";

import {
  FLOW_DRAFT_SCHEMA,
  flowDraftKey,
  readFlowDraft,
  shortHash,
  writeFlowDraft,
} from "@/components/flows/flow-local-draft";
import { editorDraftFromSpec } from "@/components/flows/use-flow-editor";
import { allowFlowDrafts } from "@/lib/flow-draft-storage";
import { EVERY_FIELD } from "@/test/flow-every-field-spec";

describe("flowDraftKey", () => {
  it("keeps a draft per tenant, person and flow", () => {
    expect(flowDraftKey("t1", "u1", "f1")).toBe(`oc8-flow-draft-t1-${shortHash("u1")}-f1`);
    expect(flowDraftKey("t1", "u1", null)).toBe(`oc8-flow-draft-t1-${shortHash("u1")}-new`);
    expect(flowDraftKey("t1", "u2", "f1")).not.toBe(flowDraftKey("t1", "u1", "f1"));
    expect(flowDraftKey("t2", "u1", "f1")).not.toBe(flowDraftKey("t1", "u1", "f1"));
  });

  it("never shows the person's subject in the key", () => {
    const key = flowDraftKey("t1", "pia@example.com", "f1")!;
    expect(key).not.toContain("pia");
    expect(key).not.toContain("@");
    expect(key).toMatch(/^oc8-flow-draft-t1-[0-9a-f]{16}-f1$/);
    expect(flowDraftKey("t1", "pia@example.com", "f1")).toBe(key);
  });

  it("keeps nothing while the tenant or the person is unknown", () => {
    expect(flowDraftKey(undefined, "u1", "f1")).toBeNull();
    expect(flowDraftKey("t1", null, "f1")).toBeNull();
    expect(flowDraftKey("", "", null)).toBeNull();
  });
});

describe("the kept draft", () => {
  const key = flowDraftKey("t1", "u1", "f1")!;
  const draft = editorDraftFromSpec(EVERY_FIELD, { assess: { x: 1, y: 2 } });

  beforeEach(() => {
    localStorage.clear();
    allowFlowDrafts();
  });

  it("is read back as written, with its schema", () => {
    writeFlowDraft(key, draft, "1.4.2");
    expect(JSON.parse(localStorage.getItem(key)!).schema).toBe(FLOW_DRAFT_SCHEMA);
    const kept = readFlowDraft(key)!;
    expect(kept.baseSemver).toBe("1.4.2");
    expect(kept.draft.stages.map((s) => s.id)).toEqual(draft.stages.map((s) => s.id));
    expect(kept.draft.layout).toEqual(draft.layout);
  });

  it.each([
    ["another schema", (s: Record<string, unknown>) => ({ ...s, schema: FLOW_DRAFT_SCHEMA + 1 })],
    ["no schema", ({ schema: _, ...s }: Record<string, unknown>) => s],
    [
      "no stages",
      (s: Record<string, unknown>) => ({ ...s, draft: { ...(s.draft as object), stages: null } }),
    ],
    [
      "a stage of an unknown kind",
      (s: Record<string, unknown>) => {
        const d = s.draft as { stages: Record<string, unknown>[] };
        return { ...s, draft: { ...d, stages: [{ ...d.stages[0], kind: "webhook" }] } };
      },
    ],
    ["no layout", (s: Record<string, unknown>) => ({ ...s, layout: "here" })],
  ])("is dropped, not restored, with %s", (_, change) => {
    writeFlowDraft(key, draft, "1.4.2");
    localStorage.setItem(key, JSON.stringify(change(JSON.parse(localStorage.getItem(key)!))));
    expect(readFlowDraft(key)).toBeNull();
    expect(localStorage.getItem(key)).toBeNull();
  });

  it("restores a draft kept before stages had titles, untitled", () => {
    writeFlowDraft(key, draft, "1.4.2");
    const stored = JSON.parse(localStorage.getItem(key)!);
    for (const stage of stored.draft.stages) delete stage.title;
    localStorage.setItem(key, JSON.stringify(stored));
    const kept = readFlowDraft(key)!;
    expect(kept.draft.stages.map((s) => s.title)).toEqual(draft.stages.map(() => ""));
  });

  it("keeps a stage's title", () => {
    const titled = { ...draft, stages: draft.stages.map((s) => ({ ...s, title: `On ${s.id}` })) };
    writeFlowDraft(key, titled, null);
    expect(readFlowDraft(key)!.draft.stages[0].title).toBe(`On ${draft.stages[0].id}`);
  });

  it("is dropped when it is no JSON", () => {
    localStorage.setItem(key, "{not json");
    expect(readFlowDraft(key)).toBeNull();
    expect(localStorage.getItem(key)).toBeNull();
  });
});
