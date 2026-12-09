import { describe, expect, it } from "vitest";
import { describeBatchError } from "@/lib/agent-batches";

const t = (en: string) => en;
const err = (body: Record<string, unknown>) => new Error(JSON.stringify(body));

describe("describeBatchError", () => {
  it("names the reason of batch_unavailable", () => {
    expect(describeBatchError(err({ error: "batch_unavailable", reason: "unpublished" }), t)).toBe(
      "Publish the agent before running a batch",
    );
    expect(describeBatchError(err({ error: "batch_unavailable", reason: "runtime" }), t)).toBe(
      "Batch runs are not available for this runtime",
    );
    expect(describeBatchError(err({ error: "batch_unavailable", reason: "archived" }), t)).toBe(
      "This agent is archived.",
    );
  });

  it("joins the errors of batch_incomplete", () => {
    expect(
      describeBatchError(
        err({ error: "batch_incomplete", errors: ["no instruction", "no result columns"] }),
        t,
      ),
    ).toBe("The batch is not ready yet: no instruction; no result columns");
  });

  it("explains that a flow's batch runs by itself", () => {
    expect(describeBatchError(err({ error: "flow_batch" }), t)).toBe(
      "A flow runs this batch: it resumes by itself and can only be cancelled.",
    );
  });
});
