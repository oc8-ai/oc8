import { describe, expect, it } from "vitest";

import { newStageDraft } from "@/components/flows/flow-draft";
import { availableData } from "@/components/flows/inspector/data-groups";
import { emptyResultField } from "@/lib/result-fields";

const t = (en: string) => en;

describe("availableData", () => {
  it("offers no condition path with whitespace, start key or result field", () => {
    const assess = newStageDraft("assess");
    assess.kind = "agent";
    assess.agent.fields = [
      { ...emptyResultField(), name: "summary" },
      { ...emptyResultField(), name: "due date" },
    ];
    const stages = [assess, newStageDraft("after")];
    const startKeys = ["customer", "order no"];
    const paths = (condition: boolean) =>
      availableData(stages, 1, t, { condition, startKeys }).flatMap((g) =>
        g.fields.map((f) => f.path),
      );
    expect(paths(false)).toEqual(
      expect.arrayContaining(["order no", "stages.assess.result.due date"]),
    );
    expect(paths(true)).toEqual(["customer", "stages.assess.result.summary"]);
  });
});
