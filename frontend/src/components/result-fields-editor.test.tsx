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

function Harness({ noun }: { noun?: "column" | "field" }) {
  const [value, setValue] = useState<ResultFieldDraft[]>(toResultFieldDrafts([]));
  return (
    <>
      <ResultFieldsEditor value={value} onChange={setValue} noun={noun} />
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
});
