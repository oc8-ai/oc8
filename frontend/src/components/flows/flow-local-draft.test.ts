import { describe, expect, it } from "vitest";

import { flowDraftKey } from "@/components/flows/flow-local-draft";

describe("flowDraftKey", () => {
  it("keeps a draft per tenant, person and flow", () => {
    expect(flowDraftKey("t1", "u1", "f1")).toBe("oc8-flow-draft-t1-u1-f1");
    expect(flowDraftKey("t1", "u1", null)).toBe("oc8-flow-draft-t1-u1-new");
    expect(flowDraftKey("t1", "u2", "f1")).not.toBe(flowDraftKey("t1", "u1", "f1"));
  });

  it("keeps nothing while the tenant or the person is unknown", () => {
    expect(flowDraftKey(undefined, "u1", "f1")).toBeNull();
    expect(flowDraftKey("t1", null, "f1")).toBeNull();
    expect(flowDraftKey("", "", null)).toBeNull();
  });
});
