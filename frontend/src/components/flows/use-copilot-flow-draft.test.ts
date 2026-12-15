// `incomingFrom` turns a Copilot draft into an editor draft, or null for one
// the editor cannot open. A throw in what the editor computes from the draft
// as it renders would leave a blank page, so that is tried here too.

import { describe, expect, it, vi } from "vitest";

const { boom } = vi.hoisted(() => ({ boom: { on: false } }));
vi.mock("@/components/flows/flow-draft", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/flows/flow-draft")>();
  return {
    ...actual,
    buildFlowSpec: (...args: Parameters<typeof actual.buildFlowSpec>) => {
      if (boom.on) throw new TypeError("cannot read it");
      return actual.buildFlowSpec(...args);
    },
  };
});

import { incomingFrom } from "@/components/flows/use-copilot-flow-draft";

const spec = {
  id: "quote",
  trigger: { from_department_id: "d-sales", event: "work.requested" },
  stages: [
    {
      id: "price",
      kind: "agent",
      agent: { agent_id: "a-1", instruction: "Price it", result_fields: [{ name: "x" }] },
    },
  ],
};

describe("incomingFrom", () => {
  it("opens a draft whose result field has no description", () => {
    boom.on = false;
    const draft = incomingFrom(spec, null, null);
    expect(draft?.stages[0].agent.fields[0].description).toBe("");
  });

  it("opens no draft the editor would fail on as it renders", () => {
    boom.on = true;
    expect(incomingFrom(spec, null, null)).toBeNull();
    boom.on = false;
  });
});
