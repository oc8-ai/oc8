// A field with `shown_when` shows only while the select it names holds one of
// the listed values; a hidden field is neither required nor an error.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import {
  emptyRequiredFields,
  fieldShown,
  urlFieldsWithoutScheme,
} from "@/components/connections/login-fields";
import { PluginSetupFields } from "@/components/plugin-setup-fields";
import type { PluginSetupSpec } from "@/lib/hooks";

const fields = [
  { key: "mode", label: "Mode", kind: "select", required: true, default: "a", options: ["a", "b"] },
  {
    key: "a_url",
    label: "A address",
    kind: "url",
    required: true,
    shown_when: { field: "mode", any_of: ["a"] },
  },
  {
    key: "b_token",
    label: "B token",
    kind: "password",
    required: true,
    shown_when: { field: "mode", any_of: ["b"] },
  },
];

describe("fieldShown", () => {
  it("uses the select's value, else its default", () => {
    expect(fieldShown(fields[1], {}, fields)).toBe(true);
    expect(fieldShown(fields[2], {}, fields)).toBe(false);
    expect(fieldShown(fields[2], { mode: "b" }, fields)).toBe(true);
    expect(fieldShown(fields[0], { mode: "b" }, fields)).toBe(true);
  });

  it("leaves hidden fields out of the required and address checks", () => {
    expect(emptyRequiredFields(fields, { mode: "a" }).map((f) => f.key)).toEqual(["a_url"]);
    expect(emptyRequiredFields(fields, { mode: "b" }).map((f) => f.key)).toEqual(["b_token"]);
    expect(urlFieldsWithoutScheme(fields, { mode: "b", a_url: "no-scheme" })).toEqual([]);
  });
});

describe("PluginSetupFields shown_when", () => {
  function Harness() {
    const [values, setValues] = useState<Record<string, string>>({});
    const setup = { title: "T", description: "", submit_label: "Go", fields } as PluginSetupSpec;
    return (
      <QueryClientProvider client={new QueryClient()}>
        <PluginSetupFields setup={setup} values={values} onChange={setValues} />
      </QueryClientProvider>
    );
  }

  it("shows a field only while its select holds a listed value", () => {
    render(<Harness />);
    expect(screen.getByLabelText(/^a address/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^b token/i)).toBeNull();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "b" } });
    expect(screen.queryByLabelText(/^a address/i)).toBeNull();
    expect(screen.getByLabelText(/^b token/i)).toBeInTheDocument();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "a" } });
    expect(screen.getByLabelText(/^a address/i)).toBeInTheDocument();
  });
});
