import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import { citations } from "@/components/citations";

// The cases the server's rule is tested with.
const CASES = JSON.parse(
  readFileSync(resolve(process.cwd(), "../backend/tests/records/citations.json"), "utf8"),
) as [string, number[]][];

describe("a number in an answer", () => {
  it.each(CASES)("%j cites %j", (text, cited) => {
    expect([...new Set(citations(text).map(({ n }) => n))].sort()).toEqual(cited);
  });
});
