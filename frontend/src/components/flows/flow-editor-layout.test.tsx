// The editor's shell per screen width: the inspector as a panel, a drawer or
// a sheet, the palette as a rail or the "+" menu, the problems popover, and
// which keys reach the editor while the inspector holds the focus.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { focusFieldIn } from "@/components/flows/field-focus";
import { FlowEditor } from "@/components/flows/flow-editor";
import { revealViewport, MIN_READABLE_ZOOM } from "@/components/flows/flow-graph";
import {
  INSPECTOR_WIDTH_KEY,
  readInspectorWidth,
  saveInspectorWidth,
} from "@/components/flows/inspector/inspector-width";
import { coveredInset, editorLayoutFor } from "@/components/flows/use-editor-layout";
import { editorDraftFromSpec, emptyEditorDraft } from "@/components/flows/use-flow-editor";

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
vi.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => false }));

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

/** A screen `width` px wide: width queries answer for it, others do not match. */
function atWidth(width: number) {
  vi.stubGlobal("matchMedia", (query: string) => {
    const min = /min-width:\s*(\d+)px/.exec(query);
    const max = /max-width:\s*(\d+)px/.exec(query);
    const matches =
      (!!min || !!max) && (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    };
  });
}

const spec = {
  id: "offer",
  version: "1.0.0",
  trigger: { from_department_id: "d-sales", event: "work.requested" },
  stages: [
    { id: "draft", kind: "agent", agent: { agent_id: "a-1", instruction: "Write" } },
    {
      id: "finance",
      kind: "approval",
      title: "Check the offer",
      after: "draft.completed",
      approval: { department_id: "d-finance", title: "Check" },
    },
  ],
};

const node = (id: string) => screen.findByTestId(`graph-stage-${id}`);
const inspectedId = () =>
  (screen.queryByLabelText("Stage id") as HTMLInputElement | null)?.value ?? undefined;
const deleteTool = () => screen.getAllByRole("button", { name: "Delete" })[0] as HTMLButtonElement;

/** The "+ Add stage" menu, opened from the keyboard. (A pointer press in
 *  jsdom, where nothing has a size, lands on the panel's resize handle.) */
const openAddMenu = () =>
  fireEvent.keyDown(screen.getByRole("button", { name: "Add stage" }), { key: "Enter" });

beforeEach(() => window.localStorage.clear());
afterEach(() => vi.unstubAllGlobals());

describe("editorLayoutFor", () => {
  it("puts the inspector in a panel, a drawer or a sheet by width", () => {
    expect(editorLayoutFor(2560)).toBe("panel");
    expect(editorLayoutFor(1280)).toBe("panel");
    expect(editorLayoutFor(1279)).toBe("drawer");
    expect(editorLayoutFor(1024)).toBe("drawer");
    expect(editorLayoutFor(1023)).toBe("sheet");
    expect(editorLayoutFor(768)).toBe("sheet");
  });
});

describe("The editor at each width", () => {
  it("shows the rail, the canvas and the inspector side by side from 1280", async () => {
    atWidth(1440);
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    expect(screen.getByRole("region", { name: "Stages to add" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add stage" })).toBeTruthy();
    const panel = screen.getByTestId("flow-inspector-container");
    expect(panel.dataset.form).toBe("panel");
    // With nothing selected it shows the flow.
    expect(within(panel).getByTestId("flow-panel")).toBeTruthy();
    expect(screen.getByRole("separator")).toBeTruthy();
    fireEvent.click(await node("finance"));
    expect(inspectedId()).toBe("finance");
  });

  it.each([
    [1100, "drawer"],
    [900, "sheet"],
  ])("at %i opens the inspector as a %s on selection, without the rail", async (width, form) => {
    atWidth(width);
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    expect(screen.queryByRole("region", { name: "Stages to add" })).toBeNull();
    expect(screen.queryByTestId("flow-inspector-container")).toBeNull();
    fireEvent.click(await node("finance"));
    const container = await screen.findByTestId("flow-inspector-container");
    expect(container.dataset.form).toBe(form);
    expect(container.getAttribute("role")).toBe("dialog");
    expect(inspectedId()).toBe("finance");
    // The header names the stage by its title.
    expect(within(container).getByRole("heading", { name: /Check the offer/ })).toBeTruthy();
  });

  it("opens the flow's own fields in the drawer from the toolbar", async () => {
    atWidth(1100);
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    fireEvent.click(screen.getByRole("button", { name: "Flow settings" }));
    const container = await screen.findByTestId("flow-inspector-container");
    expect(within(container).getByTestId("flow-panel")).toBeTruthy();
  });
});

describe("Keys while the inspector has the focus", () => {
  it.each([1100, 900])(
    "at %i: Delete in the inspector keeps the stage; Escape closes, then deselects",
    async (width) => {
      atWidth(width);
      render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
      fireEvent.click(await node("finance"));
      const container = await screen.findByTestId("flow-inspector-container");
      const button = within(container).getAllByRole("button")[0];
      button.focus();
      fireEvent.keyDown(button, { key: "Delete" });
      fireEvent.keyDown(button, { key: "Backspace" });
      expect(screen.getByTestId("graph-stage-finance")).toBeTruthy();

      // The first Escape closes the drawer or sheet; the stage stays selected.
      fireEvent.keyDown(button, { key: "Escape" });
      await waitFor(() => expect(screen.queryByTestId("flow-inspector-container")).toBeNull());
      expect(deleteTool().disabled).toBe(false);
      // The next one deselects it.
      fireEvent.keyDown(document.body, { key: "Escape" });
      await waitFor(() => expect(deleteTool().disabled).toBe(true));
      expect(screen.getByTestId("graph-stage-finance")).toBeTruthy();
    },
  );

  it.each([1100, 900])(
    "at %i: Escape in the stage id undoes the typing and keeps the drawer open",
    async (width) => {
      atWidth(width);
      render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
      fireEvent.click(await node("finance"));
      const container = await screen.findByTestId("flow-inspector-container");
      fireEvent.click(within(container).getByRole("button", { name: "Advanced" }));
      const id = within(container).getByLabelText("Stage id") as HTMLInputElement;
      act(() => id.focus());
      fireEvent.change(id, { target: { value: "finance-typed" } });
      fireEvent.keyDown(id, { key: "Escape" });
      expect(id.value).toBe("finance");
      // The drawer or sheet stays, on the same stage.
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(screen.getByTestId("flow-inspector-container")).toBe(container);
      expect(inspectedId()).toBe("finance");
    },
  );

  it("at 1440: Delete in the inspector panel keeps the stage, on the canvas removes it", async () => {
    atWidth(1440);
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    fireEvent.click(await node("finance"));
    const inspector = screen.getByTestId("flow-inspector");
    const button = within(inspector).getAllByRole("button")[0];
    button.focus();
    fireEvent.keyDown(button, { key: "Delete" });
    expect(screen.getByTestId("graph-stage-finance")).toBeTruthy();
    fireEvent.keyDown(document.body, { key: "Delete" });
    await waitFor(() => expect(screen.queryByTestId("graph-stage-finance")).toBeNull());
  });

  it("at 1440: the panel's body keeps its last field clear of the Copilot button", async () => {
    atWidth(1440);
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    expect(screen.getByTestId("flow-inspector-body").className).toContain(
      "pb-[calc(5rem+env(safe-area-inset-bottom,0px))]",
    );
  });

  it("at 1440: the panel's close button deselects", async () => {
    atWidth(1440);
    render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
    fireEvent.click(await node("finance"));
    fireEvent.click(screen.getByRole("button", { name: "Close the inspector" }));
    await waitFor(() => expect(inspectedId()).toBeUndefined());
    expect(screen.getByTestId("flow-panel")).toBeTruthy();
  });
});

describe("Adding stages", () => {
  it("adds from the rail and from the + menu", async () => {
    atWidth(1440);
    render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
    const rail = screen.getByRole("region", { name: "Stages to add" });
    fireEvent.click(within(rail).getByRole("button", { name: "Add stage: Agent" }));
    expect(await node("stage-1")).toBeTruthy();
    openAddMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Approval" }));
    expect(await node("stage-2")).toBeTruthy();
    expect(inspectedId()).toBe("stage-2");
  });

  it("adds from the + menu where there is no rail, and opens the new stage", async () => {
    atWidth(900);
    render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
    openAddMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Handoff" }));
    expect(await node("stage-1")).toBeTruthy();
    const container = await screen.findByTestId("flow-inspector-container");
    expect(container.dataset.form).toBe("sheet");
    expect(inspectedId()).toBe("stage-1");
  });
});

describe("The problems popover", () => {
  it.each([1440, 1100])(
    "at %i lists the problems; an entry selects its stage and moves the focus there",
    async (width) => {
      atWidth(width);
      render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
      openAddMenu();
      fireEvent.click(await screen.findByRole("menuitem", { name: "Agent" }));
      await node("stage-1");
      // Away from the stage: the drawer closes, the pane deselects.
      fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
      fireEvent.keyDown(document.body, { key: "Escape" });
      await waitFor(() => expect(inspectedId()).toBeUndefined());

      fireEvent.click(screen.getByRole("button", { name: /to fix before publishing$/ }));
      const problems = await screen.findByTestId("flow-problems");
      expect(within(problems).getByText(/Name the flow/)).toBeTruthy();
      fireEvent.click(within(problems).getByRole("button", { name: "stage-1: pick an agent." }));
      await waitFor(() => expect(inspectedId()).toBe("stage-1"));
      // On the field the problem is about: the agent's.
      await waitFor(() =>
        expect(document.activeElement?.closest('[data-field-key="agent"]')).toBeTruthy(),
      );
      expect(screen.getByTestId("flow-inspector").contains(document.activeElement)).toBe(true);
    },
  );

  it("says when there is nothing to fix", async () => {
    atWidth(1440);
    const approvalOnly = { ...spec, stages: [{ ...spec.stages[1], after: undefined }] };
    render(<FlowEditor initial={editorDraftFromSpec(approvalOnly, null)} />, { wrapper });
    expect(screen.getByRole("button", { name: "Nothing to fix" })).toBeTruthy();
  });
});

describe("focusFieldIn", () => {
  it("focuses the field with the key, or the inspector itself", () => {
    document.body.innerHTML = `
      <section id="root" tabindex="-1">
        <label data-field-key="agent">Agent <select aria-label="Agent"><option>a</option></select></label>
        <input data-field-key="instruction" aria-label="Instruction" />
      </section>`;
    const root = document.getElementById("root")!;
    focusFieldIn(root, "instruction");
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Instruction");
    // A wrapper with the key: its first control.
    focusFieldIn(root, "agent");
    expect(document.activeElement?.tagName).toBe("SELECT");
    // A key nobody has yet, or none: the inspector.
    focusFieldIn(root, "nope");
    expect(document.activeElement).toBe(root);
    focusFieldIn(root, undefined);
    expect(document.activeElement).toBe(root);
  });

  it("finds a field in the inspector's header, its control before an ⓘ", () => {
    document.body.innerHTML = `
      <aside data-flow-inspector="">
        <div data-field-key="title"><input aria-label="Stage title" /></div>
        <section id="root" tabindex="-1">
          <div data-field-key="retries"><button>ⓘ</button><input aria-label="Retries" /></div>
        </section>
      </aside>`;
    const root = document.getElementById("root")!;
    focusFieldIn(root, "title");
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Stage title");
    focusFieldIn(root, "retries");
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Retries");
  });
});

describe("The inspector width", () => {
  it("reads the kept width in rem within 22 to 40, else 26", () => {
    expect(readInspectorWidth()).toBe(26);
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, "30");
    expect(readInspectorWidth()).toBe(30);
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, "10");
    expect(readInspectorWidth()).toBe(22);
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, "99");
    expect(readInspectorWidth()).toBe(40);
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, "wide");
    expect(readInspectorWidth()).toBe(26);
    // Empty is unset, not 0 (which would read as the narrowest).
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, "");
    expect(readInspectorWidth()).toBe(26);
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, "  ");
    expect(readInspectorWidth()).toBe(26);
  });

  it("keeps a dragged width in rem, and none that was never laid out", () => {
    saveInspectorWidth(480);
    expect(window.localStorage.getItem(INSPECTOR_WIDTH_KEY)).toBe("30");
    saveInspectorWidth(0);
    expect(window.localStorage.getItem(INSPECTOR_WIDTH_KEY)).toBe("30");
  });
});

describe("revealViewport", () => {
  const size = { width: 1000, height: 600 };
  const box = { x: 100, y: 100, width: 240, height: 96 };

  it("leaves a readable view that shows the stage alone", () => {
    expect(revealViewport({ x: 0, y: 0, zoom: 1 }, size, box)).toBeNull();
    expect(revealViewport({ x: 0, y: 0, zoom: 1.5 }, size, box)).toBeNull();
  });

  it("zooms in to a readable zoom around the stage", () => {
    const next = revealViewport({ x: 0, y: 0, zoom: 0.5 }, size, box)!;
    expect(next.zoom).toBe(MIN_READABLE_ZOOM);
    // The stage's middle is the view's.
    expect(next.x + (box.x + box.width / 2) * next.zoom).toBeCloseTo(size.width / 2);
    expect(next.y + (box.y + box.height / 2) * next.zoom).toBeCloseTo(size.height / 2);
  });

  it("brings a stage out of view into it at the same zoom", () => {
    const next = revealViewport({ x: 0, y: 0, zoom: 1.2 }, size, { ...box, x: 2000 })!;
    expect(next.zoom).toBe(1.2);
    expect(next.x + (2000 + box.width / 2) * 1.2).toBeCloseTo(size.width / 2);
  });
});

describe("revealViewport beside the drawer or under the sheet", () => {
  const size = { width: 1000, height: 600 };
  const box = { x: 100, y: 100, width: 240, height: 96 };

  it("centres the stage left of a drawer covering the right", () => {
    const inset = { right: 400, bottom: 0 };
    // In view without the drawer, under it with: it moves.
    const under = { ...box, x: 700 };
    expect(revealViewport({ x: 0, y: 0, zoom: 1 }, size, under)).toBeNull();
    const next = revealViewport({ x: 0, y: 0, zoom: 1 }, size, under, inset)!;
    expect(next.x + (under.x + under.width / 2) * next.zoom).toBeCloseTo((1000 - 400) / 2);
    expect(next.y + (under.y + under.height / 2) * next.zoom).toBeCloseTo(600 / 2);
    // Clear of it: nothing moves.
    expect(revealViewport({ x: 0, y: 0, zoom: 1 }, size, box, inset)).toBeNull();
  });

  it("centres the stage above a sheet covering the bottom", () => {
    const inset = { right: 0, bottom: 300 };
    const under = { ...box, y: 400 };
    const next = revealViewport({ x: 0, y: 0, zoom: 1 }, size, under, inset)!;
    expect(next.x + (under.x + under.width / 2) * next.zoom).toBeCloseTo(1000 / 2);
    expect(next.y + (under.y + under.height / 2) * next.zoom).toBeCloseTo((600 - 300) / 2);
  });
});

describe("coveredInset", () => {
  const view = { width: 1100, height: 900 };
  it("is the part of the pane the drawer covers on the right", () => {
    // The drawer is 26rem (416 px) wide; the pane ends 20 px from the right.
    expect(coveredInset("drawer", { right: 1080, bottom: 880 }, view, 16)).toEqual({
      right: 1080 - (1100 - 416),
      bottom: 0,
    });
  });
  it("is the part of the pane the sheet covers at the bottom", () => {
    // The sheet is half the height (450 px).
    expect(coveredInset("sheet", { right: 1080, bottom: 880 }, view, 16)).toEqual({
      right: 0,
      bottom: 880 - 450,
    });
  });
  it("is nothing for the panel, which covers no canvas", () => {
    expect(coveredInset("panel", { right: 1080, bottom: 880 }, view, 16)).toEqual({
      right: 0,
      bottom: 0,
    });
  });
});

/** Put each stage's node at a place on the screen (jsdom lays out nothing),
 *  and the canvas pane at 0..1000 x 100..900. */
function placeNodes(rects: Record<string, { left: number; top: number }>) {
  const pane = document.querySelector<HTMLElement>(".react-flow__pane")!;
  pane.getBoundingClientRect = () =>
    ({
      left: 0,
      top: 100,
      right: 1000,
      bottom: 900,
      x: 0,
      y: 100,
      width: 1000,
      height: 800,
      toJSON() {},
    }) as DOMRect;
  for (const el of document.querySelectorAll<HTMLElement>(".react-flow__node")) {
    const at = rects[el.dataset.id ?? ""] ?? { left: -1000, top: -1000 };
    el.getBoundingClientRect = () =>
      ({
        ...at,
        x: at.left,
        y: at.top,
        right: at.left + 240,
        bottom: at.top + 96,
        width: 240,
        height: 96,
        toJSON() {},
      }) as DOMRect;
  }
}

/** The overlay of the drawer or sheet open now. */
const overlay2 = () =>
  screen.getByTestId("flow-inspector-container").previousElementSibling as HTMLElement;

describe("The canvas beside an open drawer or sheet", () => {
  it.each([1100, 900])(
    "at %i a press on another stage opens that one; on the empty canvas closes",
    async (width) => {
      atWidth(width);
      render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, { wrapper });
      const draftKey = (await node("draft")).closest<HTMLElement>(".react-flow__node")!.dataset.id!;
      fireEvent.click(await node("finance"));
      const container = await screen.findByTestId("flow-inspector-container");
      // The canvas stays in sight: the sheet's overlay does not dim it; the
      // drawer is not modal and has none (it stops under the toolbar).
      const sibling = container.previousElementSibling as HTMLElement | null;
      const overlay = width === 1100 ? document.body : sibling!;
      if (width === 1100) expect(sibling?.className ?? "").not.toContain("fixed inset-0");
      else expect(overlay.className).toContain("bg-transparent");
      expect(inspectedId()).toBe("finance");

      placeNodes({ [draftKey]: { left: 100, top: 100 } });
      fireEvent.pointerDown(overlay, { clientX: 150, clientY: 120, button: 0 });
      await waitFor(() => expect(inspectedId()).toBe("draft"));
      expect(screen.getByTestId("flow-inspector-container")).toBe(container);

      // A node panned up under the toolbar, out of the pane: a press there
      // (on the toolbar) picks nothing and closes.
      placeNodes({ [draftKey]: { left: 100, top: 20 } });
      fireEvent.pointerDown(overlay, { clientX: 150, clientY: 40, button: 0 });
      await waitFor(() => expect(screen.queryByTestId("flow-inspector-container")).toBeNull());
      expect(deleteTool().disabled).toBe(false);
      expect(screen.getByRole("button", { name: "Flow settings" })).toBeTruthy();
      fireEvent.click(await node("draft"));
      await screen.findByTestId("flow-inspector-container");
      expect(inspectedId()).toBe("draft");

      fireEvent.pointerDown(overlay2(), { clientX: 600, clientY: 500, button: 0 });
      await waitFor(() => expect(screen.queryByTestId("flow-inspector-container")).toBeNull());
    },
  );
});

describe("The panel's width when the screen widens", () => {
  it("reads the kept width again each time the panel comes back", async () => {
    atWidth(1440);
    const { rerender } = render(<FlowEditor initial={editorDraftFromSpec(spec, null)} />, {
      wrapper,
    });
    expect(screen.getByTestId("flow-inspector-container").dataset.width).toBe("26");
    atWidth(1100);
    rerender(<FlowEditor initial={editorDraftFromSpec(spec, null)} />);
    await waitFor(() => expect(screen.queryByTestId("flow-inspector-container")).toBeNull());
    // Another tab (or an earlier drag) kept a new width meanwhile.
    window.localStorage.setItem(INSPECTOR_WIDTH_KEY, "34");
    atWidth(1440);
    act(() => rerender(<FlowEditor initial={editorDraftFromSpec(spec, null)} />));
    expect(screen.getByTestId("flow-inspector-container").dataset.width).toBe("34");
  });
});
