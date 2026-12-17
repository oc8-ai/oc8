import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, downloadFlowStageTable } from "@/lib/api";
import {
  describeFlowRefusal,
  forEachStartKeys,
  startData,
  startDataKeyProblem,
  startDataKeys,
  startDataListProblem,
} from "@/lib/flows";

describe("startData", () => {
  it("stores a plain number as a number", () => {
    expect(startData([{ key: "budget", value: " 5000 " }])).toEqual({ budget: 5000 });
    expect(startData([{ key: "rate", value: "-0.5" }])).toEqual({ rate: -0.5 });
    expect(startData([{ key: "zero", value: "0" }])).toEqual({ zero: 0 });
    expect(startData([{ key: "frac", value: "0.25" }])).toEqual({ frac: 0.25 });
  });

  it("keeps a leading zero or a leading plus as text", () => {
    expect(startData([{ key: "agent", value: "007" }])).toEqual({ agent: "007" });
    expect(startData([{ key: "zip", value: "01067" }])).toEqual({ zip: "01067" });
    expect(startData([{ key: "phone", value: "+4930123" }])).toEqual({ phone: "+4930123" });
    expect(startData([{ key: "n", value: "-007" }])).toEqual({ n: "-007" });
  });

  it("drops blank keys and trims keys", () => {
    expect(
      startData([
        { key: "  customer ", value: "ACME" },
        { key: " ", value: "x" },
      ]),
    ).toEqual({ customer: "ACME" });
  });
});

describe("startDataKeyProblem", () => {
  const t = (en: string) => en;

  it("refuses a key with a dot, which no placeholder or condition could read", () => {
    expect(startDataKeyProblem([{ key: "customer.name", value: "x" }], t)).toMatch(
      /customer\.name/,
    );
  });

  it("accepts plain keys and ignores blank rows", () => {
    expect(
      startDataKeyProblem(
        [
          { key: "customer", value: "x" },
          { key: "", value: "" },
        ],
        t,
      ),
    ).toBeNull();
  });
});

describe("startDataListProblem", () => {
  const t = (en: string) => en;

  it("refuses a value that starts with '[' but is no JSON list", () => {
    expect(startDataListProblem([{ key: "lines", value: ' ["a", ' }], ["lines"], t)).toMatch(
      /lines/,
    );
    expect(startDataListProblem([{ key: "lines", value: "[1] x" }], ["lines"], t)).toMatch(/lines/);
  });

  it("accepts a JSON list and leaves other values alone", () => {
    expect(
      startDataListProblem(
        [
          { key: "lines", value: '[{"article": "A-1"}, {"article": "B-2"}]' },
          { key: "note", value: "a [b] c" },
        ],
        ["lines"],
        t,
      ),
    ).toBeNull();
  });
});

describe("forEachStartKeys", () => {
  it("names the start keys for-each stages run over, never a stage result", () => {
    expect(
      forEachStartKeys({
        stages: [
          { id: "a", kind: "agent", agent: { instruction: "{{note}}" } },
          { id: "fe", kind: "for_each", for_each: { items: "lines" } },
          { id: "fe2", kind: "for_each", for_each: { items: "stages.a.result.list" } },
        ],
      }),
    ).toEqual(["lines"]);
    expect(forEachStartKeys(undefined)).toEqual([]);
  });

  it("leaves a bracketed text alone for a key no for-each stage reads", () => {
    const t = (en: string) => en;
    const rows = [{ key: "note", value: "[urgent] call back" }];
    expect(startDataListProblem(rows, ["lines"], t)).toBeNull();
    expect(startDataListProblem(rows, [], t)).toBeNull();
  });
});

describe("startDataKeys", () => {
  it("reads a for-each stage's start key and instruction, never the item", () => {
    expect(
      startDataKeys({
        stages: [
          {
            id: "fe",
            kind: "for_each",
            for_each: { items: "lines", instruction: "{{item.a}} {{item}} for {{customer}}" },
          },
          {
            id: "fe2",
            kind: "for_each",
            for_each: { items: "stages.x.result.list", instruction: "{{item.b}}" },
          },
        ],
      }),
    ).toEqual(["lines", "customer"]);
  });

  it("skips repeat.* inside a round set, keeps it outside, never offers __ keys", () => {
    const approval = (title: string) => ({ department_id: "d", title });
    expect(
      startDataKeys({
        stages: [
          { id: "kickoff", kind: "approval", approval: approval("Mode {{repeat.mode}}") },
          {
            id: "draft",
            kind: "agent",
            agent: {
              instruction: "Fix {{repeat.reason}} (round {{repeat.round}}) for {{customer}}",
            },
          },
          {
            id: "check",
            kind: "approval",
            after: ["draft.completed"],
            approval: approval("Was {{ repeat.previous }}"),
          },
          {
            id: "finance",
            kind: "approval",
            after: "check.approved",
            condition: "$.__history.finance == x",
            repeat: { back_to: "draft", when: "rejected", max: 2 },
            approval: approval("Offer {{__repeat.finance.reason}}"),
          },
        ],
      }),
    ).toEqual(["repeat.mode", "customer"]);
  });
});

describe("downloadFlowStageTable", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    window.localStorage.clear();
  });

  it("asks the stage's table export in the chosen format", async () => {
    window.localStorage.setItem("oc8-dev-token", "tok");
    const fetch = vi.fn(async () => new Response("x", { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const file = await downloadFlowStageTable("run 1", "price", "xlsx");
    const url = String((fetch.mock.calls[0] as unknown[])[0]);
    expect(url).toMatch(/\/flow-runs\/run%201\/stages\/price\/table\?format=xlsx$/);
    expect(file.filename).toBe("flow-table.xlsx");
  });
});

describe("describeFlowRefusal", () => {
  const t = (en: string, de: string) => `${en}|${de}`;
  const refusal = (error: string, message: string) =>
    describeFlowRefusal(new ApiError(message, 403, { detail: { error, message } }), t, (id) => id);

  it("words a department refusal in both languages, not the server's English", () => {
    const r = refusal("flow_department_forbidden", "You may not manage flows in this department");
    expect(r.message).toBe(
      "You may not manage flows in this department|Du darfst in dieser Abteilung keine Flows verwalten",
    );
    expect(r.lines).toEqual([]);
  });

  it("words the open-runs refusal of an archive", () => {
    const r = refusal("open_runs_in_other_department", "server text");
    expect(r.message).toBe(
      "This flow has open runs in a department where you may not manage flows|Dieser Flow hat offene Runs in einer Abteilung, in der du keine Flows verwalten darfst",
    );
  });
});
