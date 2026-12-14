import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FlowEditor, LAYOUT_SAVE_DELAY_MS } from "@/components/flows/flow-editor";
import {
  editorDraftFromSpec,
  emptyEditorDraft,
  useFlowEditor,
} from "@/components/flows/use-flow-editor";
import { fitDuration, usePrefersReducedMotion } from "@/components/flows/use-reduced-motion";
import { api } from "@/lib/api";

vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});
const mobile = vi.hoisted(() => ({ value: false }));
vi.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => mobile.value }));

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

/** draft (agent) -> finance (approval) -> deliver (handoff), and audit
 *  waiting for draft and finance both. */
const spec = {
  id: "offer",
  version: "1.0.0",
  trigger: { from_department_id: "d-sales", event: "work.requested" },
  stages: [
    { id: "draft", kind: "agent", agent: { agent_id: "a-1", instruction: "Write" } },
    {
      id: "finance",
      kind: "approval",
      after: "draft.completed",
      approval: { department_id: "d-finance", title: "Check" },
    },
    {
      id: "deliver",
      kind: "handoff",
      after: "finance.approved",
      handoff: { type: "order", to_department_id: "d-ops" },
    },
    {
      id: "audit",
      kind: "handoff",
      after: ["draft.failed", "finance.rejected"],
      handoff: { type: "audit", to_department_id: "d-ops" },
    },
  ],
};

const node = (id: string) => screen.findByTestId(`graph-stage-${id}`);
/** The id of the stage the inspector shows; undefined while it shows none. */
const inspectedId = () =>
  (
    within(screen.getByTestId("flow-inspector")).queryByLabelText(
      "Stage id",
    ) as HTMLInputElement | null
  )?.value;
const keyOf = (d: { stages: { id: string; key: string }[] }, id: string) =>
  d.stages.find((s) => s.id === id)!.key;

beforeEach(() => {
  mobile.value = false;
  vi.mocked(toast.error).mockReset();
  vi.mocked(toast.success).mockReset();
  vi.mocked(toast.warning).mockReset();
  vi.mocked(api.put).mockReset();
  vi.mocked(api.put).mockImplementation(async (_path, body) => body);
});

describe("FlowEditor", () => {
  it("adds a stage from the palette and selects it", async () => {
    render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Add stage: Approval" }));
    const added = await node("stage-1");
    expect(within(added).getByText("Approval")).toBeTruthy();
    expect(inspectedId()).toBe("stage-1");
    // A second one goes where the first is not.
    fireEvent.click(screen.getByRole("button", { name: "Add stage: Agent" }));
    const second = (await node("stage-2")).closest(".react-flow__node") as HTMLElement;
    const first = added.closest(".react-flow__node") as HTMLElement;
    expect(second.style.transform).not.toBe(first.style.transform);
  });

  it("deletes the selected stage with the Delete key and undoes it", async () => {
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    fireEvent.click(await node("deliver"));
    expect(inspectedId()).toBe("deliver");
    fireEvent.keyDown(document.body, { key: "Delete" });
    await waitFor(() => expect(screen.queryByTestId("graph-stage-deliver")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(await node("deliver")).toBeTruthy();
    // And again from the keyboard.
    fireEvent.keyDown(document.body, { key: "z", shiftKey: true, ctrlKey: true });
    await waitFor(() => expect(screen.queryByTestId("graph-stage-deliver")).toBeNull());
    fireEvent.keyDown(document.body, { key: "z", metaKey: true });
    expect(await node("deliver")).toBeTruthy();
  });

  it("leaves keys typed elsewhere alone: a field, a dialog", async () => {
    render(
      <>
        <FlowEditor initial={editorDraftFromSpec(spec, null)} />
        <input aria-label="Other field" />
        <div role="dialog">
          <button type="button">Close</button>
        </div>
      </>,
      { wrapper },
    );
    fireEvent.click(await node("deliver"));
    fireEvent.keyDown(screen.getByLabelText("Other field"), { key: "Backspace" });
    fireEvent.keyDown(screen.getByRole("button", { name: "Close" }), { key: "Backspace" });
    fireEvent.keyDown(screen.getByRole("button", { name: "Close" }), { key: "z", ctrlKey: true });
    // Already handled by someone else.
    const handled = new KeyboardEvent("keydown", {
      key: "Delete",
      bubbles: true,
      cancelable: true,
    });
    handled.preventDefault();
    document.body.dispatchEvent(handled);
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getByTestId("graph-stage-deliver")).toBeTruthy();
    expect(inspectedId()).toBe("deliver");
  });

  it("deletes a selected edge from the toolbar", async () => {
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    await node("deliver");
    const labels = await screen.findAllByTestId("graph-edge-label");
    expect(labels).toHaveLength(4);
    fireEvent.click(labels.find((l) => l.textContent === "approved")!);
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.getAllByTestId("graph-edge-label")).toHaveLength(3));
    expect(screen.getAllByTestId("graph-edge-label").map((l) => l.textContent)).not.toContain(
      "approved",
    );
  });

  it("switches a stage waiting for two outcomes between any and all", async () => {
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    const audit = await node("audit");
    const all = within(audit).getByRole("button", { name: "Start after all of them" });
    expect(all.getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(all);
    await waitFor(() =>
      expect(
        within(screen.getByTestId("graph-stage-audit"))
          .getByRole("button", { name: "Start after all of them" })
          .getAttribute("aria-pressed"),
      ).toBe("true"),
    );
    // A stage with one incoming edge has no such choice.
    expect(within(await node("deliver")).queryByRole("group", { name: "Wait for" })).toBeNull();
  });

  it("lists the problems, marks their stages and focuses one on click", async () => {
    render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Add stage: Agent" }));
    fireEvent.click(screen.getByRole("button", { name: /to fix before publishing$/ }));
    const problems = screen.getByTestId("flow-problems");
    // The flow's own fields, and the new stage's.
    expect(within(problems).getByText(/Name the flow/)).toBeTruthy();
    const pick = within(problems).getByRole("button", { name: "stage-1: pick an agent." });
    expect(within(await node("stage-1")).getByTestId("graph-stage-problems").textContent).toBe("3");
    fireEvent.click(screen.getByTestId("graph-stage-stage-1").closest(".react-flow__pane")!);
    await waitFor(() => expect(inspectedId()).toBeUndefined());
    fireEvent.click(pick);
    expect(inspectedId()).toBe("stage-1");
  });

  it("shows a phone the flow read-only", async () => {
    mobile.value = true;
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    expect(screen.getByText(/Edit on a larger screen/)).toBeTruthy();
    expect(await node("draft")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Add stage/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
    expect(screen.getByRole("group", { name: "The flow's stages as a diagram" })).toBeTruthy();
  });

  it("saves the published stages' positions once, a moment after they move", async () => {
    const saved = { draft: { x: 900, y: 0 }, finance: { x: 900, y: 200 } };
    render(
      <FlowEditor
        initial={editorDraftFromSpec(spec, saved)}
        flowId="f1"
        publishedIds={["draft", "finance", "deliver", "audit"]}
        savedLayout={saved}
      />,
      { wrapper },
    );
    await node("draft");
    // Opening the editor saves nothing.
    await new Promise((r) => setTimeout(r, LAYOUT_SAVE_DELAY_MS + 100));
    expect(api.put).not.toHaveBeenCalled();
    // Three moves in a row (arrange, undo, redo): one save, of the last.
    fireEvent.click(screen.getByRole("button", { name: "Auto-arrange" }));
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    fireEvent.click(screen.getByRole("button", { name: "Redo" }));
    expect(api.put).not.toHaveBeenCalled();
    await waitFor(() => expect(api.put).toHaveBeenCalledTimes(1), { timeout: 2000 });
    const [path, body] = vi.mocked(api.put).mock.calls[0] as [
      string,
      { layout: Record<string, { x: number; y: number }> },
    ];
    expect(path).toBe("/flows/f1/layout");
    expect(Object.keys(body.layout).sort()).toEqual(["audit", "deliver", "draft", "finance"]);
    expect(body.layout.draft).not.toEqual({ x: 900, y: 0 });
  });

  it("saves a pending move once when the editor closes, and says when that fails", async () => {
    const saved = { draft: { x: 900, y: 0 } };
    vi.mocked(api.put).mockRejectedValue(new Error("offline"));
    const { unmount } = render(
      <FlowEditor
        initial={editorDraftFromSpec(spec, saved)}
        flowId="f1"
        publishedIds={["draft", "finance", "deliver", "audit"]}
        savedLayout={saved}
      />,
      { wrapper },
    );
    await node("draft");
    fireEvent.click(screen.getByRole("button", { name: "Auto-arrange" }));
    unmount();
    await waitFor(() => expect(api.put).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, LAYOUT_SAVE_DELAY_MS + 100));
    expect(api.put).toHaveBeenCalledTimes(1);
    expect(toast.error).toHaveBeenCalledWith("Could not save where the stages are", {
      description: "offline",
    });
  });

  it("saves no positions for a new flow", async () => {
    render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Add stage: Agent" }));
    fireEvent.click(screen.getByRole("button", { name: "Auto-arrange" }));
    await new Promise((r) => setTimeout(r, LAYOUT_SAVE_DELAY_MS + 100));
    expect(api.put).not.toHaveBeenCalled();
  });
});

describe("FlowEditor keyboard", () => {
  it("opens a focused stage in the inspector with Enter, and closes it with Escape", async () => {
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    const stage = (await node("finance")).closest(".react-flow__node") as HTMLElement;
    expect(stage.getAttribute("tabindex")).toBe("0");
    expect(stage.getAttribute("aria-label")).toBeTruthy();
    expect(inspectedId()).toBeUndefined();
    stage.focus();
    fireEvent.keyDown(stage, { key: "Enter" });
    await waitFor(() => expect(inspectedId()).toBe("finance"));
    fireEvent.keyDown(stage, { key: "Escape" });
    await waitFor(() => expect(inspectedId()).toBeUndefined());
    expect(screen.getByTestId("flow-panel")).toBeTruthy();
    // The stage itself stays.
    expect(screen.getByTestId("graph-stage-finance")).toBeTruthy();
  });

  it("leaves Escape typed in a field alone", async () => {
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    fireEvent.click(await node("finance"));
    fireEvent.keyDown(within(screen.getByTestId("flow-inspector")).getByLabelText("Stage id"), {
      key: "Escape",
    });
    expect(inspectedId()).toBe("finance");
  });

  it("names every outcome handle", async () => {
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    const draft = await node("draft");
    expect(within(draft).getByLabelText("Outcome completed: drag to a stage")).toBeTruthy();
    expect(within(draft).getByLabelText("Outcome failed: drag to a stage")).toBeTruthy();
  });

  it("reaches the palette with Tab: its entries are buttons", async () => {
    render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
    const palette = await screen.findByRole("region", { name: "Stages to add" });
    const entries = within(palette).getAllByRole("button");
    expect(entries.length).toBeGreaterThan(3);
    for (const entry of entries) expect(entry.getAttribute("tabindex")).not.toBe("-1");
  });
});

describe("usePrefersReducedMotion", () => {
  function stub(reduce: boolean) {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: reduce && query === "(prefers-reduced-motion: reduce)",
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
  }
  afterEach(() => vi.unstubAllGlobals());

  it("glides the view only when motion is welcome", () => {
    stub(true);
    const reduced = renderHook(() => usePrefersReducedMotion()).result.current;
    expect(reduced).toBe(true);
    expect(fitDuration(reduced)).toBe(0);
    stub(false);
    const normal = renderHook(() => usePrefersReducedMotion()).result.current;
    expect(normal).toBe(false);
    expect(fitDuration(normal)).toBeGreaterThan(0);
  });

  it("is false where there is no matchMedia", () => {
    vi.stubGlobal("matchMedia", undefined);
    expect(renderHook(() => usePrefersReducedMotion()).result.current).toBe(false);
  });
});

describe("useFlowEditor", () => {
  const open = () =>
    renderHook(() => useFlowEditor(editorDraftFromSpec(spec, null)), { wrapper }).result;

  it("connects an outcome to a later stage", () => {
    const editor = open();
    const d = editor.current.draft;
    act(() =>
      editor.current.connect({
        source: keyOf(d, "draft"),
        sourceHandle: "completed",
        target: keyOf(d, "deliver"),
      }),
    );
    const deliver = editor.current.draft.stages.find((s) => s.id === "deliver")!;
    expect(deliver.after).toEqual(["finance.approved", "draft.completed"]);
    expect(toast.error).not.toHaveBeenCalled();
    expect(editor.current.canUndo).toBe(true);
  });

  it("refuses a loop it cannot make a repeat with a toast and changes nothing", () => {
    const editor = open();
    const d = editor.current.draft;
    const connection = {
      source: keyOf(d, "deliver"),
      sourceHandle: "skipped",
      target: keyOf(d, "draft"),
    };
    expect(editor.current.isValidConnection(connection)).toBe(false);
    act(() => editor.current.connect(connection));
    expect(toast.error).toHaveBeenCalledWith(
      "A repeat goes back on an outcome the stage ends with, never on skipped.",
    );
    // Going back where another repeat already goes: they would share stages.
    act(() =>
      editor.current.connect({
        source: keyOf(d, "finance"),
        sourceHandle: "rejected",
        target: keyOf(d, "draft"),
      }),
    );
    const before = editor.current.draft;
    act(() =>
      editor.current.connect({
        source: keyOf(before, "deliver"),
        sourceHandle: "rejected",
        target: keyOf(before, "finance"),
      }),
    );
    expect(vi.mocked(toast.error).mock.calls.at(-1)?.[0]).toMatch(/must not share stages/);
    expect(editor.current.draft).toBe(before);
  });

  it("makes a drop on an earlier stage a repeat rule", () => {
    const editor = open();
    const d = editor.current.draft;
    act(() =>
      editor.current.connect({
        source: keyOf(d, "finance"),
        sourceHandle: "rejected",
        target: keyOf(d, "draft"),
      }),
    );
    const finance = editor.current.draft.stages.find((s) => s.id === "finance")!;
    expect(finance.repeat).toMatchObject({ backTo: "draft", when: "rejected", max: 3 });
    expect(toast.success).toHaveBeenCalled();
  });

  it("says which rule a dragged repeat replaced", () => {
    const editor = open();
    const d = editor.current.draft;
    const drop = (target: string) =>
      act(() =>
        editor.current.connect({
          source: keyOf(editor.current.draft, "deliver"),
          sourceHandle: "rejected",
          target: keyOf(editor.current.draft, target),
        }),
      );
    expect(d.stages.find((s) => s.id === "deliver")!.repeat).toBeNull();
    drop("finance");
    expect(vi.mocked(toast.success).mock.calls.at(-1)?.[0]).toMatch(/^Repeat added/);
    drop("draft");
    expect(vi.mocked(toast.success).mock.calls.at(-1)?.[0]).toBe(
      "Repeat replaced: on rejected, deliver now goes back to draft (its rule back to finance is gone).",
    );
  });

  it("adds no undo step when auto-arrange moves nothing", () => {
    const editor = open();
    act(() => editor.current.autoArrange());
    expect(editor.current.canUndo).toBe(false);
    const key = keyOf(editor.current.draft, "deliver");
    act(() => editor.current.moveStage(key, { x: 5, y: 7 }));
    act(() => editor.current.autoArrange());
    act(() => editor.current.autoArrange());
    act(() => editor.current.undo());
    expect(editor.current.draft.layout.deliver).toEqual({ x: 5, y: 7 });
  });

  it("says so when removing an edge takes a repeat rule with it", () => {
    const editor = open();
    const d = editor.current.draft;
    act(() =>
      editor.current.connect({
        source: keyOf(d, "finance"),
        sourceHandle: "rejected",
        target: keyOf(d, "draft"),
      }),
    );
    const key = keyOf(editor.current.draft, "draft");
    act(() => editor.current.select({ stage: key }));
    act(() => editor.current.removeSelection());
    expect(toast.warning).toHaveBeenCalledWith(expect.stringMatching(/repeat rule went too/));
    expect(editor.current.draft.layout.draft).toBeUndefined();
    act(() => editor.current.undo());
    expect(editor.current.draft.layout.draft).toBeDefined();
  });

  it("moves a stage as one undoable step", () => {
    const editor = open();
    const key = keyOf(editor.current.draft, "deliver");
    act(() => editor.current.moveStage(key, { x: 5, y: 7 }));
    expect(editor.current.draft.layout.deliver).toEqual({ x: 5, y: 7 });
    act(() => editor.current.undo());
    expect(editor.current.draft.layout.deliver).not.toEqual({ x: 5, y: 7 });
  });

  it("lands a second added stage below the first, and one added with a stage selected below that stage", () => {
    const editor = open();
    let first = "";
    let second = "";
    act(() => {
      first = editor.current.addStage("agent");
    });
    act(() => {
      second = editor.current.addStage("approval");
    });
    const at = (key: string) =>
      editor.current.draft.layout[editor.current.draft.stages.find((s) => s.key === key)!.id];
    expect(at(second).x).toBe(at(first).x);
    expect(at(second).y).toBeGreaterThan(at(first).y + 96);

    const anchor = keyOf(editor.current.draft, "draft");
    const anchorAt = editor.current.draft.layout.draft;
    act(() => editor.current.select({ stage: anchor }));
    let third = "";
    act(() => {
      third = editor.current.addStage("agent");
    });
    expect(at(third).x).toBe(anchorAt.x);
    expect(at(third).y).toBeGreaterThan(anchorAt.y + 96);
  });
});
