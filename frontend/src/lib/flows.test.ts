import { describe, expect, it } from "vitest";

import { startData, startDataKeyProblem } from "@/lib/flows";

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
