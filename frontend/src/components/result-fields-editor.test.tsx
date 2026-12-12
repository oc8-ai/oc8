import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";

import { ResultFieldsEditor } from "@/components/result-fields-editor";
import {
  resultFieldsValid,
  toResultFieldDrafts,
  toResultFields,
  type ResultFieldDraft,
} from "@/lib/result-fields";
import type { ResultColumn } from "@/lib/agent-batches";

function Harness({ noun, allowList }: { noun?: "column" | "field"; allowList?: boolean }) {
  const [value, setValue] = useState<ResultFieldDraft[]>(toResultFieldDrafts([]));
  return (
    <>
      <ResultFieldsEditor value={value} onChange={setValue} noun={noun} allowList={allowList} />
      <output data-testid="fields">{JSON.stringify(toResultFields(value))}</output>
    </>
  );
}

describe("ResultFieldsEditor", () => {
  it("starts with one empty column that cannot be removed", () => {
    render(<Harness />);
    expect(screen.getAllByLabelText(/Result column \d+ name/)).toHaveLength(1);
    expect(
      (screen.getByRole("button", { name: "Remove column" }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });

  it("adds up to ten columns", () => {
    render(<Harness />);
    const add = screen.getByRole("button", { name: "Add column" });
    for (let i = 0; i < 12; i++) fireEvent.click(add);
    expect(screen.getAllByLabelText(/Result column \d+ name/)).toHaveLength(10);
    expect((add as HTMLButtonElement).disabled).toBe(true);
  });

  it("names a flow's entries result fields", () => {
    render(<Harness noun="field" />);
    expect(screen.getByLabelText("Result field 1 name")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add field" })).toBeTruthy();
  });

  it("asks for options on a choice and hands them back as a list", () => {
    render(<Harness />);
    fireEvent.change(screen.getByLabelText("Result column 1 name"), {
      target: { value: " Tier " },
    });
    fireEvent.change(screen.getByLabelText("Result column 1 type"), {
      target: { value: "choice" },
    });
    fireEvent.change(screen.getByLabelText("Result column 1 options"), {
      target: { value: "a, b,, c" },
    });
    expect(JSON.parse(screen.getByTestId("fields").textContent ?? "")).toEqual([
      { name: "Tier", description: "", type: "choice", options: ["a", "b", "c"] },
    ]);
  });

  it("offers no list without allowList", () => {
    render(<Harness />);
    const types = Array.from(
      (screen.getByLabelText("Result column 1 type") as HTMLSelectElement).options,
    ).map((o) => o.value);
    expect(types).not.toContain("list");
  });

  it("edits a list's item fields, which cannot be lists themselves", () => {
    render(<Harness noun="field" allowList />);
    fireEvent.change(screen.getByLabelText("Result field 1 name"), {
      target: { value: "positions" },
    });
    fireEvent.change(screen.getByLabelText("Result field 1 type"), {
      target: { value: "list" },
    });
    const itemType = screen.getByLabelText(
      "Result field 1, item field 1 type",
    ) as HTMLSelectElement;
    expect(Array.from(itemType.options).map((o) => o.value)).not.toContain("list");
    fireEvent.change(screen.getByLabelText("Result field 1, item field 1 name"), {
      target: { value: "article" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add item field" }));
    fireEvent.change(screen.getByLabelText("Result field 1, item field 2 name"), {
      target: { value: "unit" },
    });
    fireEvent.change(screen.getByLabelText("Result field 1, item field 2 type"), {
      target: { value: "choice" },
    });
    fireEvent.change(screen.getByLabelText("Result field 1, item field 2 options"), {
      target: { value: "pc, kg" },
    });
    expect(JSON.parse(screen.getByTestId("fields").textContent ?? "")).toEqual([
      {
        name: "positions",
        description: "",
        type: "list",
        item_fields: [
          { name: "article", description: "", type: "string" },
          { name: "unit", description: "", type: "choice", options: ["pc", "kg"] },
        ],
      },
    ]);
  });
});

describe("toResultFieldDrafts", () => {
  it("reads a list's item fields back", () => {
    const fields = [
      {
        name: "positions",
        description: "d",
        type: "list" as const,
        item_fields: [{ name: "unit", description: "", type: "choice" as const, options: ["pc"] }],
      },
    ];
    expect(toResultFields(toResultFieldDrafts(fields))).toEqual(fields);
  });

  it("keeps an option with a comma as one option", () => {
    const fields: ResultColumn[] = [
      { name: "size", description: "", type: "choice", options: ["a, b", "c"] },
    ];
    const drafts = toResultFieldDrafts(fields);
    expect(drafts[0].options).toEqual(["a, b", "c"]);
    expect(toResultFields(drafts)).toEqual(fields);
  });

  it("writes back keys it does not model, on a field and on an item field", () => {
    const fields = [
      {
        name: "positions",
        description: "",
        type: "list",
        unit_hint: "pieces",
        item_fields: [{ name: "qty", description: "", type: "number", min: 0 }],
      },
    ] as unknown as ResultColumn[];
    expect(toResultFields(toResultFieldDrafts(fields))).toStrictEqual(fields);
  });
});

describe("resultFieldsValid", () => {
  it("needs a name on every field and options on a choice", () => {
    expect(resultFieldsValid([])).toBe(false);
    expect(resultFieldsValid([{ name: "", description: "", type: "string" }])).toBe(false);
    expect(resultFieldsValid([{ name: "a", description: "", type: "choice", options: [] }])).toBe(
      false,
    );
    expect(resultFieldsValid([{ name: "a", description: "", type: "number" }])).toBe(true);
  });

  it("needs 1 to 10 valid scalar item fields on a list", () => {
    const list = (item_fields: ResultColumn[]) => [
      { name: "l", description: "", type: "list" as const, item_fields },
    ];
    const scalar = (name: string): ResultColumn => ({ name, description: "", type: "string" });
    expect(resultFieldsValid(list([]))).toBe(false);
    expect(resultFieldsValid(list([scalar("")]))).toBe(false);
    expect(resultFieldsValid(list(Array.from({ length: 11 }, (_, i) => scalar(`f${i}`))))).toBe(
      false,
    );
    expect(resultFieldsValid(list(list([scalar("x")])))).toBe(false);
    expect(resultFieldsValid(list([scalar("x")]))).toBe(true);
  });
});
