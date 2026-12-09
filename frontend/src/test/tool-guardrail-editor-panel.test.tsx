import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ToolGuardrailEditorPanel } from "@/components/tool-guardrail-editor-panel";
import type { McpConnection } from "@/lib/hooks";

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useConnectionToolNames: () => ({ data: { names: ["merge_pr", "delete_branch"] } }),
  };
});

// A preset that actually restricts something -- unlike a blanket "grants
// everything" preset, this decomposes into one per-function row (`merge_pr`,
// approval mode) in the agent-level table below.
const odooConnection = {
  name: "odoo",
  guardrailPresets: [
    {
      key: "merge_needs_approval",
      label: "Merging needs approval",
      labelTranslations: {},
      summary: "Merging a pull request needs approval.",
      summaryTranslations: {},
      recommended: true,
      read: true,
      modify: true,
      approvalActions: ["merge_pr"],
      approvalEur: null,
      only: [],
    },
  ],
  guardrailLibrary: null,
  hasValueSpec: true,
} as unknown as McpConnection;

describe("ToolGuardrailEditorPanel", () => {
  it("shows no department ceiling: a frame has none above it", () => {
    render(
      <ToolGuardrailEditorPanel
        connection={undefined}
        value={{
          read: true,
          modify: true,
          approvalActions: [],
          approvalEur: null,
          only: [],
          conditions: [],
        }}
        onChange={vi.fn()}
        onCancel={vi.fn()}
        onSave={vi.fn()}
        saving={false}
      />,
    );
    expect(screen.queryByText(/department erlaubt|department allows/i)).toBeNull();
  });

  it("offers autocomplete suggestions from the connection's real tool names", () => {
    render(
      <ToolGuardrailEditorPanel
        connection={undefined}
        value={{
          read: true,
          modify: true,
          approvalActions: [],
          approvalEur: null,
          only: [],
          conditions: [],
        }}
        onChange={vi.fn()}
        onCancel={vi.fn()}
        onSave={vi.fn()}
        saving={false}
      />,
    );
    const input = screen.getByRole("combobox", { name: /freigabe|approval/i });
    expect(input.getAttribute("list")).toBeTruthy();
    const listId = input.getAttribute("list") as string;
    expect(document.getElementById(listId)?.innerHTML).toContain("merge_pr");
  });

  it("has a Cancel action that isn't the Save button", () => {
    const onCancel = vi.fn();
    render(
      <ToolGuardrailEditorPanel
        connection={undefined}
        value={{
          read: true,
          modify: true,
          approvalActions: [],
          approvalEur: null,
          only: [],
          conditions: [],
        }}
        onChange={vi.fn()}
        onCancel={onCancel}
        onSave={vi.fn()}
        saving={false}
      />,
    );
    screen.getByRole("button", { name: /abbrechen|cancel/i }).click();
    expect(onCancel).toHaveBeenCalled();
  });

  it("shows the capa's preset/library picker as full cards", () => {
    render(
      <ToolGuardrailEditorPanel
        connection={odooConnection}
        value={{
          read: true,
          modify: false,
          approvalActions: [],
          approvalEur: null,
          only: [],
          conditions: [],
        }}
        onChange={vi.fn()}
        onCancel={vi.fn()}
        onSave={vi.fn()}
        saving={false}
      />,
    );
    expect(screen.getByText("Merging needs approval")).toBeInTheDocument();
    expect(screen.getByText("Recommended")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /neue guardrail|new guardrail/i })).toBeNull();
  });

  it("edits limits, without usage", () => {
    render(
      <ToolGuardrailEditorPanel
        connection={undefined}
        value={{
          read: true,
          modify: true,
          approvalActions: [],
          approvalEur: null,
          only: [],
          conditions: [],
          limits: [{ tools: ["merge_pr"], max: 10, per: "day" }],
        }}
        onChange={vi.fn()}
        onCancel={vi.fn()}
        onSave={vi.fn()}
        saving={false}
      />,
    );
    expect(
      screen.getByRole("button", { name: /remove limit|limit entfernen/i }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/used today|heute genutzt/i)).toBeNull();
  });
});
