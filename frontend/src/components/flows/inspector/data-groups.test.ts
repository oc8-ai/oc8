import { describe, expect, it } from "vitest";

import { newStageDraft } from "@/components/flows/flow-draft";
import { availableData } from "@/components/flows/inspector/data-groups";
import { triggerStartData, type FlowTriggerDTO } from "@/lib/flow-triggers";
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

describe("a flow's triggers in Available data", () => {
  const withMapping = (startData: FlowTriggerDTO["startData"]) => ({ startData }) as FlowTriggerDTO;

  it("offers the start fields the triggers set and the event paths they read", () => {
    const data = triggerStartData([
      withMapping({ map: { kunde: "$.event.from" }, fixed: { quelle: "mail" } }),
      withMapping({ map: { betreff: "$.event.subject line" }, fixed: {} }),
    ]);
    expect(data).toEqual({
      fields: ["betreff", "kunde", "quelle"],
      eventPaths: ["event.from", "event.subject line"],
    });
    const stages = [newStageDraft("first")];
    const groups = (condition: boolean) =>
      availableData(stages, 0, t, {
        condition,
        startKeys: data.fields,
        eventPaths: data.eventPaths,
      });
    const text = groups(false);
    expect(text.find((g) => g.key === "start")?.fields.map((f) => f.path)).toEqual([
      "betreff",
      "kunde",
      "quelle",
    ]);
    expect(text.find((g) => g.key === "event")?.fields).toEqual([
      { path: "event", field: "the event" },
      { path: "event.from", field: "from" },
      { path: "event.subject line", field: "subject line" },
    ]);
    // A condition compares one value: no whole event, no path with whitespace.
    expect(
      groups(true)
        .find((g) => g.key === "event")
        ?.fields.map((f) => f.path),
    ).toEqual(["event.from"]);
  });

  it("offers no event without a trigger", () => {
    const groups = availableData([newStageDraft("first")], 0, t, { startKeys: [] });
    expect(groups.find((g) => g.key === "event")).toBeUndefined();
  });
});
