// Publishing from the canvas editor, and the unpublished draft kept in this
// browser: version bump, layout, a publish that lost a race, restore and
// discard, "Save as new flow", the leave warning, and the inspector's edits
// under undo.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FlowEditor } from "@/components/flows/flow-editor";
import { flowDraftKey, writeFlowDraft } from "@/components/flows/flow-local-draft";
import { editorDraftFromSpec, type EditorDraft } from "@/components/flows/use-flow-editor";
import { FREE_VERSION_TRIES, LOCAL_DRAFT_DELAY_MS } from "@/components/flows/use-flow-publish";
import {
  api,
  ApiError,
  COMMUNITY_TOKEN_KEY,
  SIGNED_OUT_KEY,
  endLocalSession,
  whenAnotherPersonSignsIn,
} from "@/lib/api";
import { allowFlowDrafts } from "@/lib/flow-draft-storage";
import { EVERY_FIELD } from "@/test/flow-every-field-spec";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});

const KEY = flowDraftKey("t1", "u1", "f1")!;

/** intake (handoff, with a payload map) -> order (handoff behind a gate). */
const spec = {
  id: "offer",
  version: "1.0.4",
  trigger: { from_department_id: "d-sales", event: "work.requested" },
  stages: [
    {
      id: "intake",
      kind: "handoff",
      handoff: {
        type: "lead",
        to_department_id: "d-finance",
        gate: "auto",
        payload_map: { customer: "$.customer", total: "$.order_total" },
      },
    },
    {
      id: "order",
      kind: "handoff",
      after: "intake.completed",
      handoff: { type: "order", to_department_id: "d-ops", gate: "approval" },
    },
  ],
};

const saved = { intake: { x: 10, y: 20 }, order: { x: 10, y: 220 } };
const opened = () => editorDraftFromSpec(spec, saved);

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

let flows: { id: string; name: string; semver?: string; versionCount?: number }[] = [];

beforeEach(() => {
  localStorage.clear();
  allowFlowDrafts();
  flows = [{ id: "f1", name: "offer" }];
  vi.mocked(toast.success).mockReset();
  vi.mocked(api.post).mockReset();
  vi.mocked(api.put).mockReset();
  vi.mocked(api.put).mockImplementation(async (_path, body) => body);
  vi.mocked(api.get).mockReset();
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path.startsWith("/departments?"))
      return {
        items: [
          { id: "d-sales", name: "Sales" },
          { id: "d-finance", name: "Finance" },
          { id: "d-ops", name: "Operations" },
        ],
        totalCount: 3,
      };
    if (path.startsWith("/agents?")) return { items: [], totalCount: 0 };
    if (path === "/flows") return flows;
    if (path.startsWith("/flows/startable-agents")) return [];
    throw new Error(`unexpected GET ${path}`);
  });
});

type Props = Partial<Parameters<typeof FlowEditor>[0]>;

/** The editor on flow f1 at `semver`, as the edit route opens it. */
function edit(props: Props = {}, initial: EditorDraft = opened()) {
  return render(
    <FlowEditor
      initial={initial}
      flowId="f1"
      semver="1.0.4"
      versionCount={5}
      publishedIds={["intake", "order"]}
      savedLayout={saved}
      draftKey={KEY}
      {...props}
    />,
    { wrapper },
  );
}

const publishButton = (root: HTMLElement = document.body) =>
  within(root).getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
/** The problems list: the count beside Publish opens it. */
function problemsList(): HTMLElement {
  const open = screen.queryByTestId("flow-problems");
  if (open) return open;
  fireEvent.click(document.getElementById("flow-problems")!);
  return screen.getByTestId("flow-problems");
}
const inspector = (root: HTMLElement = document.body) => within(root).getByTestId("flow-inspector");
const field = (label: string, root?: HTMLElement) =>
  within(inspector(root)).getByLabelText(label) as HTMLInputElement;
/** Choose the flow's "From department" once the departments have loaded. */
const pickDepartment = async (id: string, root?: HTMLElement) => {
  await waitFor(() =>
    expect(field("From department", root).querySelector(`option[value="${id}"]`)).toBeTruthy(),
  );
  fireEvent.change(field("From department", root), { target: { value: id } });
};
const node = (id: string) => screen.findByTestId(`graph-stage-${id}`);
/** A handoff's "To department" card. */
const departmentCard = (name: string) =>
  waitFor(() =>
    within(within(inspector()).getByRole("radiogroup", { name: "To department" })).getByRole(
      "radio",
      { name },
    ),
  );
/** Unfold the inspector's "Advanced" section. */
const openAdvanced = () => {
  const toggle = within(inspector()).getByRole("button", { name: "Advanced" });
  if (toggle.getAttribute("aria-expanded") === "false") fireEvent.click(toggle);
};
const posted = (call = 0) =>
  vi.mocked(api.post).mock.calls[call][1] as {
    spec: Record<string, unknown> & { stages: Record<string, unknown>[] };
    layout: Record<string, unknown>;
    flowId?: string;
  };
const stored = (key = KEY) => JSON.parse(localStorage.getItem(key) ?? "null");
const waitForSave = () => new Promise((r) => setTimeout(r, LOCAL_DRAFT_DELAY_MS + 100));

describe("Publishing from the editor", () => {
  it("publishes the next patch version with the draft's own stage positions", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v6",
      flowId: "f1",
      name: "offer",
      semver: "1.0.5",
    });
    const initial = { ...opened(), layout: { ...opened().layout, gone: { x: 1, y: 1 } } };
    edit({}, initial);
    await node("order");
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const body = posted();
    expect(vi.mocked(api.post).mock.calls[0][0]).toBe("/flows");
    expect(body.spec).toMatchObject({ id: "offer", version: "1.0.5" });
    expect(body.layout).toEqual(saved);
    // The version goes onto this flow by its id: a seeded flow's name is not
    // its spec id, and the name alone would make another flow.
    expect(body.flowId).toBe("f1");
    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    expect(vi.mocked(toast.success).mock.calls[0][0]).toBe("Published version 1.0.5");
    // The next publish follows the one just made.
    await waitFor(() => expect(publishButton().textContent).toContain("Publish 1.0.6"));
  });

  it("publishes a non-semver flow as 1.0.<versions + 1>", async () => {
    edit({ semver: "v2", versionCount: 3 });
    await node("order");
    expect(publishButton().textContent).toContain("Publish 1.0.4");
  });

  it("is held while there is something to fix, saying how much", async () => {
    const initial = opened();
    initial.stages = initial.stages.map((s) =>
      s.id === "order" ? { ...s, handoff: { ...s.handoff, toDepartmentId: "" } } : s,
    );
    edit({}, initial);
    await node("order");
    expect(publishButton().disabled).toBe(true);
    expect(screen.getByRole("button", { name: "1 to fix before publishing" })).toBeTruthy();
    expect(within(problemsList()).getByText(/^order: /)).toBeTruthy();
    fireEvent.click(publishButton());
    expect(api.post).not.toHaveBeenCalled();
  });

  it.each([
    [
      "a duplicate version",
      new ApiError("x", 400, { detail: "flow version 1.0.5 already exists" }),
    ],
    ["a conflict", new ApiError("x", 409, { detail: "conflict" })],
  ])("says the flow changed elsewhere on %s and keeps the draft", async (_, error) => {
    vi.mocked(api.post).mockRejectedValue(error);
    edit();
    await node("order");
    await pickDepartment("d-finance");
    fireEvent.click(publishButton());
    expect(
      await screen.findByText(
        "This flow was changed by someone else — reload to see the new version",
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Reload" })).toBeTruthy();
    // Kept at once, and still in the editor.
    expect(stored()).toMatchObject({
      draft: { fromDepartmentId: "d-finance" },
      baseSemver: "1.0.4",
    });
    expect(field("From department").value).toBe("d-finance");
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("takes the next free version when an older version holds the one computed", async () => {
    // The flow is still at 1.0.4 with 5 versions: a reload would not help.
    // Found by its id: a seeded flow's name is not its spec id.
    flows = [{ id: "f1", name: "Offer (seeded)", semver: "1.0.4", versionCount: 5 }];
    vi.mocked(api.post)
      .mockRejectedValueOnce(
        new ApiError("x", 400, { detail: "flow version 1.0.5 already exists" }),
      )
      .mockRejectedValueOnce(
        new ApiError("x", 400, { detail: "flow version 1.0.6 already exists" }),
      )
      .mockResolvedValueOnce({ id: "v8", flowId: "f1", name: "offer", semver: "1.0.7" });
    edit();
    await node("order");
    await pickDepartment("d-finance");
    fireEvent.click(publishButton());
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith("Published version 1.0.7", expect.anything()),
    );
    expect([0, 1, 2].map((i) => posted(i).spec.version)).toEqual(["1.0.5", "1.0.6", "1.0.7"]);
    expect([0, 1, 2].map((i) => posted(i).flowId)).toEqual(["f1", "f1", "f1"]);
    expect(screen.queryByText(/changed by someone else/)).toBeNull();
    expect(localStorage.getItem(KEY)).toBeNull();
    await waitFor(() => expect(publishButton().textContent).toContain("Publish 1.0.8"));
  });

  it("gives up after a few taken versions and shows the server's message", async () => {
    flows = [{ id: "f1", name: "offer", semver: "1.0.4", versionCount: 5 }];
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("flow version already exists", 400, {
        detail: "flow version 1.0.5 already exists",
      }),
    );
    edit();
    await node("order");
    await pickDepartment("d-finance");
    fireEvent.click(publishButton());
    expect(await screen.findByText("flow version already exists")).toBeTruthy();
    expect(api.post).toHaveBeenCalledTimes(1 + FREE_VERSION_TRIES);
    expect(posted(FREE_VERSION_TRIES).spec.version).toBe("1.0.10");
    expect(screen.queryByText(/changed by someone else/)).toBeNull();
    expect(stored()).toMatchObject({ draft: { fromDepartmentId: "d-finance" } });
  });

  it("holds publishing while a stage reads one that was deleted", async () => {
    const stages = EVERY_FIELD.stages as { id: string }[];
    edit(
      {
        semver: "1.4.2",
        versionCount: 3,
        publishedIds: stages.map((s) => s.id),
        savedLayout: null,
      },
      editorDraftFromSpec(EVERY_FIELD, null),
    );
    fireEvent.click(await node("assess"));
    fireEvent.keyDown(document.body, { key: "Delete" });
    await waitFor(() => expect(screen.queryByTestId("graph-stage-assess")).toBeNull());
    expect(
      within(problemsList()).getByText(
        /\{\{stages\.assess\.result\.risk\}\} reads stage 'assess', which does not exist/,
      ),
    ).toBeTruthy();
    expect(publishButton().disabled).toBe(true);
    fireEvent.click(publishButton());
    expect(api.post).not.toHaveBeenCalled();
  });

  it("lets the second of two tabs publishing one flow keep its draft", async () => {
    // Both tabs opened 1.0.4; the first to publish takes 1.0.5.
    vi.mocked(api.post)
      .mockResolvedValueOnce({ id: "v6", flowId: "f1", name: "offer", semver: "1.0.5" })
      .mockRejectedValueOnce(
        new ApiError("x", 400, { detail: "flow version 1.0.5 already exists" }),
      );
    const first = edit().container;
    const second = edit().container;
    await within(second).findByTestId("graph-stage-order");
    await pickDepartment("d-finance", first);
    await pickDepartment("d-ops", second);
    await waitForSave();

    fireEvent.click(publishButton(first));
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith("Published version 1.0.5", expect.anything()),
    );
    // Publishing cleared the draft kept for the flow ...
    expect(localStorage.getItem(KEY)).toBeNull();

    fireEvent.click(publishButton(second));
    expect(
      await within(second).findByText(
        "This flow was changed by someone else — reload to see the new version",
      ),
    ).toBeTruthy();
    // ... and the second tab's edit is back in it, on the version it knew.
    expect(posted(1).spec.version).toBe("1.0.5");
    expect(stored()).toMatchObject({ draft: { fromDepartmentId: "d-ops" }, baseSemver: "1.0.4" });
    expect(field("From department", second).value).toBe("d-ops");
    expect(within(first).queryByText(/changed by someone else/)).toBeNull();
  });

  it("publishes a new flow at 1.0.0 and hands over its id", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v1",
      flowId: "f9",
      name: "lead",
      semver: "1.0.0",
    });
    const onPublished = vi.fn();
    const initial = { ...opened(), id: "", name: "" };
    const key = flowDraftKey("t1", "u1", null)!;
    render(<FlowEditor initial={initial} draftKey={key} onPublished={onPublished} />, { wrapper });
    await node("order");
    fireEvent.change(field("Flow id"), { target: { value: "Lead intake" } });
    expect(field("Flow id").value).toBe("lead-intake");
    await waitForSave();
    expect(stored(key)).not.toBeNull();
    fireEvent.click(publishButton());
    await waitFor(() => expect(onPublished).toHaveBeenCalledWith("f9"));
    expect(posted().spec).toMatchObject({ id: "lead-intake", version: "1.0.0" });
    expect(posted()).not.toHaveProperty("flowId");
    expect(localStorage.getItem(key)).toBeNull();
  });

  it("refuses a new flow an id another flow has", async () => {
    const initial = { ...opened(), id: "", name: "" };
    render(<FlowEditor initial={initial} />, { wrapper });
    await node("order");
    fireEvent.change(field("Flow id"), { target: { value: "offer" } });
    await waitFor(() => expect(publishButton().disabled).toBe(true));
    expect(within(inspector()).getByRole("alert").textContent).toBe(
      "A flow with this id already exists.",
    );
    // The problem leads to the id field.
    fireEvent.click(screen.getByRole("button", { name: /to fix before publishing$/ }));
    const problems = await screen.findByTestId("flow-problems");
    fireEvent.click(within(problems).getByRole("button", { name: /already exists/ }));
    await waitFor(() => expect(document.activeElement).toBe(field("Flow id")));
  });
});

describe("Republishing an untouched flow", () => {
  it("publishes every kind and field as it came, each stage's inspector opened", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v9",
      flowId: "f1",
      name: "quote",
      semver: "1.4.3",
    });
    const stages = EVERY_FIELD.stages as { id: string }[];
    edit(
      {
        semver: "1.4.2",
        versionCount: 3,
        publishedIds: stages.map((s) => s.id),
        savedLayout: null,
      },
      editorDraftFromSpec(EVERY_FIELD, null),
    );
    for (const { id } of stages) {
      fireEvent.click(await node(id));
      await waitFor(() => expect(field("Stage id").value).toBe(id));
    }
    await waitFor(() => expect(publishButton().disabled).toBe(false));
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(posted().spec).toStrictEqual({ ...EVERY_FIELD, version: "1.4.3" });
  });
});

describe("Save as new flow", () => {
  it("publishes the draft under a new id at 1.0.0 and opens that flow", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v1",
      flowId: "f2",
      name: "offer-b2b",
      semver: "1.0.0",
    });
    const onPublished = vi.fn();
    edit({ onPublished });
    await node("order");
    // A published flow keeps its id.
    expect(field("Flow id").readOnly).toBe(true);
    await pickDepartment("d-ops");
    await waitForSave();
    fireEvent.click(within(inspector()).getByRole("button", { name: "Save as new flow…" }));
    fireEvent.change(field("New flow id"), { target: { value: "offer" } });
    expect(within(inspector()).getByRole("alert").textContent).toBe(
      "A flow with this id already exists.",
    );
    const submit = within(inspector()).getByRole("button", { name: "Publish as new flow" });
    expect((submit as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(field("New flow id"), { target: { value: "Offer B2B" } });
    fireEvent.click(submit);
    await waitFor(() => expect(onPublished).toHaveBeenCalledWith("f2"));
    expect(posted().spec).toMatchObject({
      id: "offer-b2b",
      version: "1.0.0",
      trigger: { from_department_id: "d-ops", event: "work.requested" },
    });
    expect(posted().layout).toEqual(saved);
    expect(posted()).not.toHaveProperty("flowId");
    // The edit went into the new flow: nothing is left to restore here.
    expect(localStorage.getItem(KEY)).toBeNull();
  });
});

describe("Save as new flow while there is something to fix", () => {
  it("holds the new flow's publish too, saying how much", async () => {
    const initial = opened();
    initial.stages = initial.stages.map((s) =>
      s.id === "order" ? { ...s, handoff: { ...s.handoff, toDepartmentId: "" } } : s,
    );
    edit({}, initial);
    await node("order");
    fireEvent.click(within(inspector()).getByRole("button", { name: "Save as new flow…" }));
    fireEvent.change(field("New flow id"), { target: { value: "offer-b2b" } });
    const submit = within(inspector()).getByRole("button", {
      name: "Publish as new flow (1 to fix)",
    }) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.submit(submit.closest("form")!);
    expect(api.post).not.toHaveBeenCalled();
  });
});

describe("The draft kept in this browser", () => {
  it("keeps an edit a moment after it was made, and forgets it once undone", async () => {
    edit();
    await node("order");
    await pickDepartment("d-finance");
    expect(localStorage.getItem(KEY)).toBeNull();
    await waitForSave();
    expect(stored()).toMatchObject({
      draft: { id: "offer", fromDepartmentId: "d-finance" },
      layout: saved,
      baseSemver: "1.0.4",
    });
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitForSave();
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it("offers to restore a kept draft, and restores it", async () => {
    writeFlowDraft(KEY, { ...opened(), fromDepartmentId: "d-ops" }, "1.0.4");
    edit();
    expect(await screen.findByText("Restore unsaved changes?")).toBeTruthy();
    expect(screen.getByText("This browser kept changes you had not published yet.")).toBeTruthy();
    // The offer holds the kept draft: the editor does not overwrite it.
    await waitForSave();
    expect(stored().draft.fromDepartmentId).toBe("d-ops");
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(field("From department").value).toBe("d-ops"));
    expect(screen.queryByText("Restore unsaved changes?")).toBeNull();
    expect(publishButton().textContent).toContain("Publish 1.0.5");
  });

  it("discards a kept draft, and says when it was made on an older version", async () => {
    writeFlowDraft(KEY, { ...opened(), fromDepartmentId: "d-ops" }, "1.0.2");
    edit();
    expect(await screen.findByText("Restore unsaved changes?")).toBeTruthy();
    const warning = screen.getByText(
      "They were made on version 1.0.2; the flow is now at version 1.0.4. Publishing them replaces what changed since.",
    );
    // The whole warning shows: the strip wraps, nothing is cut off.
    expect(warning.closest(".truncate")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.queryByText("Restore unsaved changes?")).toBeNull();
    expect(localStorage.getItem(KEY)).toBeNull();
    expect(field("From department").value).toBe("d-sales");
  });

  it("offers nothing when the kept draft is what the flow already is", async () => {
    writeFlowDraft(KEY, opened(), "1.0.4");
    edit();
    await node("order");
    await waitFor(() => expect(localStorage.getItem(KEY)).toBeNull());
    expect(screen.queryByText("Restore unsaved changes?")).toBeNull();
  });

  it("warns before the page unloads while there are unpublished changes", async () => {
    const onDirtyChange = vi.fn();
    edit({ onDirtyChange });
    await node("order");
    const unload = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(unload()).toBe(false);
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    await pickDepartment("d-finance");
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    expect(unload()).toBe(true);
    // Kept at once, without waiting for the autosave.
    expect(stored().draft.fromDepartmentId).toBe("d-finance");
  });
});

describe("Moving stages", () => {
  const unload = () => {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  };

  it("counts a published stage's move as no unpublished change", async () => {
    const onDirtyChange = vi.fn();
    edit({ onDirtyChange });
    await node("order");
    // Every stage here is published: arranging moves them all.
    fireEvent.click(screen.getByRole("button", { name: "Auto-arrange" }));
    await waitFor(() => expect(api.put).toHaveBeenCalled(), { timeout: 2000 });
    expect(onDirtyChange).not.toHaveBeenCalledWith(true);
    expect(unload()).toBe(false);
    await waitForSave();
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it("counts a move of a stage not yet published as a change", async () => {
    const onDirtyChange = vi.fn();
    const key = flowDraftKey("t1", "u1", null)!;
    render(<FlowEditor initial={opened()} draftKey={key} onDirtyChange={onDirtyChange} />, {
      wrapper,
    });
    await node("order");
    fireEvent.click(screen.getByRole("button", { name: "Auto-arrange" }));
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(true));
    expect(unload()).toBe(true);
    expect(stored(key).layout).not.toEqual(saved);
  });
});

describe("Signing out with the editor open", () => {
  it("writes no draft back and lets the page go", async () => {
    edit();
    await node("order");
    await pickDepartment("d-finance");
    await waitForSave();
    expect(stored()).not.toBeNull();
    endLocalSession();
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
    // Nor a later edit's autosave.
    await pickDepartment("d-ops");
    await waitForSave();
    expect(Object.keys(localStorage).filter((k) => k.startsWith("oc8-flow-draft-"))).toEqual([]);
  });
});

describe("Another tab ends the session with the editor open", () => {
  const token = (sub: string) =>
    `x.${btoa(JSON.stringify({ sub, tenant_id: "t1", iat: 1, exp: 2 }))}.y`;
  const drafts = () => Object.keys(localStorage).filter((key) => key.startsWith("oc8-flow-draft-"));
  /** The other tab has written `next` in the place of u1's token. */
  const otherTab = (next: string | null) => {
    if (next) localStorage.setItem(COMMUNITY_TOKEN_KEY, next);
    else localStorage.removeItem(COMMUNITY_TOKEN_KEY);
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: COMMUNITY_TOKEN_KEY,
        oldValue: token("u1"),
        newValue: next,
        storageArea: localStorage,
      }),
    );
  };
  let stop = () => {};
  afterEach(() => stop());

  it.each([
    ["signs out", null],
    ["signs in as somebody else", token("u2")],
  ])("%s: writes no draft back and lets the page go", async (_, next) => {
    const ended = vi.fn();
    stop = whenAnotherPersonSignsIn(ended);
    const { unmount } = edit();
    await node("order");
    await pickDepartment("d-finance");
    await waitForSave();
    expect(drafts()).toEqual([KEY]);

    otherTab(next);
    expect(ended).toHaveBeenCalledTimes(1);
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
    unmount();
    expect(drafts()).toEqual([]);
    // The other tab's session is not this one's to end.
    expect(localStorage.getItem(COMMUNITY_TOKEN_KEY)).toBe(next);
    expect(localStorage.getItem(SIGNED_OUT_KEY)).toBeNull();
  });

  it("keeps the draft and the warning when the same person's token was renewed", async () => {
    const ended = vi.fn();
    stop = whenAnotherPersonSignsIn(ended);
    edit();
    await node("order");
    await pickDepartment("d-finance");
    await waitForSave();
    otherTab(`${token("u1")}2`);
    expect(ended).not.toHaveBeenCalled();
    expect(field("From department").value).toBe("d-finance");
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
    expect(drafts()).toEqual([KEY]);
  });

  it("keeps what the new person has already drafted", async () => {
    stop = whenAnotherPersonSignsIn(vi.fn());
    const theirs = flowDraftKey("t1", "u2", "f1")!;
    localStorage.setItem(theirs, "{}");
    localStorage.setItem(flowDraftKey("t2", "u2", "f1")!, "{}");
    localStorage.setItem(KEY, "{}");
    otherTab(token("u2"));
    expect(drafts()).toEqual([theirs]);
  });
});

describe("Inspector edits", () => {
  it("makes typing into one field one undo step, a pick a step of its own", async () => {
    edit();
    fireEvent.click(await node("order"));
    const type = field("Handoff type");
    act(() => type.focus());
    for (const value of ["o", "or", "ord"]) fireEvent.change(type, { target: { value } });
    act(() => type.blur());
    fireEvent.change(field("Gate"), { target: { value: "auto" } });
    fireEvent.click(await departmentCard("Sales"));
    const undo = screen.getByRole("button", { name: "Undo" });
    fireEvent.click(undo);
    expect((await departmentCard("Operations")).getAttribute("aria-checked")).toBe("true");
    fireEvent.click(undo);
    expect(field("Gate").value).toBe("approval");
    expect(field("Handoff type").value).toBe("ord");
    fireEvent.click(undo);
    expect(field("Handoff type").value).toBe("order");
    expect((undo as HTMLButtonElement).disabled).toBe(true);
  });

  it("renames a stage with its references and its position, refusing a taken id", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v6",
      flowId: "f1",
      name: "offer",
      semver: "1.0.5",
    });
    edit();
    fireEvent.click(await node("intake"));
    openAdvanced();
    const id = field("Stage id");
    fireEvent.change(id, { target: { value: "order" } });
    fireEvent.blur(id);
    expect(within(inspector()).getByRole("alert").textContent).toBe(
      "Another stage already has this id.",
    );
    expect(field("Stage id").value).toBe("intake");

    fireEvent.change(field("Stage id"), { target: { value: "lead" } });
    fireEvent.keyDown(field("Stage id"), { key: "Enter" });
    expect(within(inspector()).queryByRole("alert")).toBeNull();
    expect(await node("lead")).toBeTruthy();
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = posted();
    expect(body.spec.stages.map((s) => s.id)).toEqual(["lead", "order"]);
    expect(body.spec.stages[1].after).toBe("lead.completed");
    expect(body.layout).toEqual({ lead: saved.intake, order: saved.order });
    // One undo puts the old id, its reference and its position back.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(await node("intake")).toBeTruthy();
  });

  it("edits a handoff's payload map and publishes it as edited", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v6",
      flowId: "f1",
      name: "offer",
      semver: "1.0.5",
    });
    edit();
    fireEvent.click(await node("intake"));
    const map = within(screen.getByTestId("payload-map"));
    expect((map.getByLabelText("Payload field 1") as HTMLInputElement).value).toBe("customer");
    expect((map.getByLabelText("Payload field 2 source") as HTMLInputElement).value).toBe(
      "$.order_total",
    );
    fireEvent.change(map.getByLabelText("Payload field 1 source"), {
      target: { value: "$.company" },
    });
    fireEvent.click(map.getByRole("button", { name: "Remove payload field 2" }));
    fireEvent.click(map.getByRole("button", { name: "Add payload field" }));
    fireEvent.change(map.getByLabelText("Payload field 2"), { target: { value: "budget" } });
    // A field without a source is said once, below the map, and holds the publish.
    expect(within(inspector()).getAllByText(/has no source/)).toHaveLength(1);
    expect(within(inspector()).getByText("Payload field 'budget' has no source.")).toBeTruthy();
    expect(map.queryByText("Say where this field's value comes from.")).toBeNull();
    expect(publishButton().disabled).toBe(true);
    fireEvent.change(map.getByLabelText("Payload field 2 source"), {
      target: { value: "$.budget_eur" },
    });
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(posted().spec.stages[0]).toMatchObject({
      handoff: { payload_map: { customer: "$.company", budget: "$.budget_eur" } },
    });
  });

  it("publishes an untouched payload map as it came", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v6",
      flowId: "f1",
      name: "offer",
      semver: "1.0.5",
    });
    edit();
    fireEvent.click(await node("intake"));
    expect(screen.getByTestId("payload-map")).toBeTruthy();
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(posted().spec).toEqual({ ...spec, version: "1.0.5" });
  });
});

describe("Stage titles", () => {
  beforeEach(() =>
    vi
      .mocked(api.post)
      .mockResolvedValue({ id: "v6", flowId: "f1", name: "offer", semver: "1.0.5" }),
  );
  const title = () => screen.getByLabelText("Stage title") as HTMLInputElement;
  const retitle = (value: string) => {
    act(() => title().focus());
    fireEvent.change(title(), { target: { value } });
  };

  it("opens an untitled flow by its ids and republishes it unchanged", async () => {
    edit();
    fireEvent.click(await node("intake"));
    expect(title().value).toBe("");
    expect(title().placeholder).toBe("intake");
    expect(screen.getByRole("heading", { name: "intake" })).toBeTruthy();
    expect((await node("order")).textContent).toContain("order");
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(posted().spec).toStrictEqual({ ...spec, version: "1.0.5" });
    expect(posted().layout).toEqual(saved);
  });

  it("keeps a published stage's id when its title changes", async () => {
    edit();
    fireEvent.click(await node("intake"));
    retitle("Lead intake");
    expect((await node("intake")).textContent).toContain("Lead intake");
    expect(field("Stage id").value).toBe("intake");
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    const body = posted();
    expect(body.spec.stages.map((s) => s.id)).toEqual(["intake", "order"]);
    expect(body.spec.stages[0]).toMatchObject({ id: "intake", title: "Lead intake" });
    expect(body.spec.stages[1].after).toBe("intake.completed");
    expect(body.layout).toEqual(saved);
  });

  it("keeps an id typed in by hand after a restore, and follows a slug or a default id", async () => {
    // A kept draft with two new stages: one whose id was typed in by hand
    // (it is neither its title's slug nor a default id), one titled and
    // slugged, and one still at its default id.
    const kept = opened();
    const [typed, slugged, fresh] = (["typed", "Lead check", ""] as const).map((title, i) => {
      const s = { ...kept.stages[0], key: `kept-${i}`, after: [], repeat: null };
      return {
        ...s,
        id: ["manual-id", "lead-check", "stage-7"][i],
        title: title === "typed" ? "Typed" : title,
      };
    });
    // `order` is published but removed in the draft: its id stays taken.
    kept.stages = [kept.stages[0], typed, slugged, fresh];
    writeFlowDraft(KEY, kept, "1.0.4");
    edit();
    fireEvent.click(await screen.findByRole("button", { name: "Restore" }));

    fireEvent.click(await node("manual-id"));
    retitle("Typed again");
    expect(await node("manual-id")).toBeTruthy();
    expect(field("Stage id").value).toBe("manual-id");

    fireEvent.click(await node("lead-check"));
    retitle("Lead review");
    expect(await node("lead-review")).toBeTruthy();

    fireEvent.click(await node("stage-7"));
    // Not the id of a published stage, even one the draft removed.
    retitle("Order");
    expect(await node("order-2")).toBeTruthy();
  });

  it("takes a new stage's id from its title, until the id is typed in", async () => {
    edit();
    await node("order");
    fireEvent.click(screen.getByRole("button", { name: "Add stage: Agent" }));
    await node("stage-3");
    for (const value of ["A", "An", "Anfrage prüfen"]) retitle(value);
    expect(await node("anfrage-pruefen")).toBeTruthy();
    expect(field("Stage id").value).toBe("anfrage-pruefen");
    // A taken slug is numbered.
    retitle("Order");
    expect(await node("order-2")).toBeTruthy();
    // The typing was one step: one undo puts the id and the title back.
    act(() => title().blur());
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(await node("stage-3")).toBeTruthy();
    expect(title().value).toBe("");

    // A cleared title gives the id a default back, its references and
    // position following; a new title is followed again.
    retitle("Anfrage prüfen");
    const slugged = await node("anfrage-pruefen");
    const at = slugged.closest(".react-flow__node")?.getAttribute("style");
    retitle("");
    expect(await node("stage-3")).toBeTruthy();
    expect(screen.queryByTestId("graph-stage-anfrage-pruefen")).toBeNull();
    expect(field("Stage id").value).toBe("stage-3");
    expect((await node("stage-3")).closest(".react-flow__node")?.getAttribute("style")).toBe(at);
    retitle("Review");
    expect(await node("review")).toBeTruthy();
    act(() => title().blur());
    retitle("");
    act(() => title().blur());

    // Once the id is typed in, the title leaves it alone.
    fireEvent.change(field("Stage id"), { target: { value: "check" } });
    fireEvent.keyDown(field("Stage id"), { key: "Enter" });
    expect(await node("check")).toBeTruthy();
    retitle("Check the order");
    expect(await node("check")).toBeTruthy();
    expect(field("Stage id").value).toBe("check");
  });
});
