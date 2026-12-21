// The inspector beside the canvas: a selected stage's fields, per kind, as
// the "New flow" dialog had them, and what publishing sends from them.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FlowEditor } from "@/components/flows/flow-editor";
import { editorDraftFromSpec, emptyEditorDraft } from "@/components/flows/use-flow-editor";
import { api, ApiError } from "@/lib/api";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});

const departments = [
  { id: "d-sales", name: "Sales" },
  { id: "d-finance", name: "Finance" },
];

/** What `GET /flows/startable-agents` says this person may put in a stage. */
const startable = [
  { id: "a-ready", name: "Researcher" },
  { id: "a-writer", name: "Writer" },
];

/** The search and limit each `GET /flows/startable-agents` asked for. */
function startableQueries(): { q: string | null; limit: string | null }[] {
  return vi
    .mocked(api.get)
    .mock.calls.map(([p]) => String(p))
    .filter((p) => p.startsWith("/flows/startable-agents"))
    .map((p) => {
      const params = new URL(p, "http://t").searchParams;
      return { q: params.get("q"), limit: params.get("limit") };
    });
}

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  localStorage.clear();
  vi.mocked(api.get).mockReset();
  vi.mocked(api.post).mockReset();
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path.startsWith("/departments?")) return { items: departments, totalCount: 2 };
    if (path.startsWith("/agents?")) return { items: [], totalCount: 0 };
    if (path === "/flows") return [];
    if (path.startsWith("/flows/startable-agents")) {
      const q = (new URL(path, "http://t").searchParams.get("q") ?? "").toLowerCase();
      return startable.filter((a) => a.name.toLowerCase().includes(q));
    }
    throw new Error(`unexpected GET ${path}`);
  });
});

const inspector = () => screen.getByTestId("flow-inspector");
const node = (id: string) => screen.findByTestId(`graph-stage-${id}`);
const field = (label: string) => within(inspector()).getByLabelText(label);
const typeInto = (label: string, value: string) =>
  fireEvent.change(field(label), { target: { value } });

async function openEditor() {
  render(<FlowEditor initial={emptyEditorDraft()} />, { wrapper });
  await screen.findByRole("button", { name: "Add stage: Agent" });
  // The departments the pickers offer.
  await waitFor(() =>
    expect(api.get).toHaveBeenCalledWith(expect.stringMatching(/^\/departments/)),
  );
}

/** Add a stage from the palette; it is selected. */
async function add(kind: "Handoff" | "Agent" | "Approval" | "For each item", id?: string) {
  fireEvent.click(screen.getByRole("button", { name: `Add stage: ${kind}` }));
  await waitFor(() => expect(within(inspector()).queryByLabelText("Stage id")).toBeTruthy());
  if (id) rename(id);
}

function rename(id: string) {
  openAdvanced();
  const input = field("Stage id");
  fireEvent.change(input, { target: { value: id } });
  fireEvent.blur(input);
}

async function select(id: string) {
  fireEvent.click(await node(id));
  await waitFor(() => expect((field("Stage id") as HTMLInputElement).value).toBe(id));
}

/** Change the selected stage's kind from the header's menu. */
async function setKind(kind: "Handoff" | "Agent" | "Approval" | "For each item") {
  fireEvent.keyDown(screen.getByRole("button", { name: "Stage actions" }), { key: "Enter" });
  fireEvent.click(await screen.findByRole("menuitemradio", { name: kind }));
}

/** The cards of a picker, by name. */
const cards = (label: string) =>
  within(within(inspector()).getByRole("radiogroup", { name: label }))
    .getAllByRole("radio")
    .map((r) => r.getAttribute("aria-label"));

/** Pick a department card ("Department", "To department"). */
async function pickDepartment(label: string, name: string) {
  const card = await waitFor(() =>
    within(within(inspector()).getByRole("radiogroup", { name: label })).getByRole("radio", {
      name,
    }),
  );
  fireEvent.click(card);
}

/** Unfold the "Advanced" section. */
function openAdvanced() {
  const toggle = within(inspector()).getByRole("button", { name: /^Advanced/ });
  if (toggle.getAttribute("aria-expanded") === "false") fireEvent.click(toggle);
}

/** An available-data chip: "<group> › <field>". */
const chipFor = (name: string) => within(inspector()).queryByRole("button", { name });

/** The flow's own fields: shown with no stage selected. */
async function fillBasics() {
  fireEvent.click(document.querySelector(".react-flow__pane")!);
  await waitFor(() => expect(within(inspector()).queryByLabelText("Flow id")).toBeTruthy());
  typeInto("Flow id", "Lead check");
  await waitFor(() => within(field("From department")).getByRole("option", { name: "Sales" }));
  typeInto("From department", "d-sales");
}

async function pickAgent(name = "Researcher") {
  const card = await waitFor(() =>
    within(within(inspector()).getByRole("radiogroup", { name: "Agent" })).getByRole("radio", {
      name,
    }),
  );
  fireEvent.click(card);
}

const publishButton = () => screen.getByRole("button", { name: /^Publish/ }) as HTMLButtonElement;
/** The problems list: the count beside Publish opens it. */
function problemsList(): HTMLElement {
  const open = screen.queryByTestId("flow-problems");
  if (open) return open;
  fireEvent.click(document.getElementById("flow-problems")!);
  return screen.getByTestId("flow-problems");
}
const problemsText = () => problemsList().textContent ?? "";

async function publish(): Promise<{
  spec: { stages: Record<string, unknown>[] } & Record<string, unknown>;
}> {
  await waitFor(() => expect(publishButton().disabled).toBe(false));
  fireEvent.click(publishButton());
  await waitFor(() => expect(api.post).toHaveBeenCalled());
  const [path, body] = vi.mocked(api.post).mock.calls[0] as [string, never];
  expect(path).toBe("/flows");
  return body;
}

describe("Stage inspector: agent and approval stages", () => {
  it("offers only the agents the server says a stage may run", async () => {
    await openEditor();
    // Not asked before there is an agent stage.
    expect(startableQueries()).toEqual([]);
    await add("Agent");
    await waitFor(() => expect(cards("Agent")).toEqual(["Researcher", "Writer"]));
    // The first page only, searched on the server.
    expect(startableQueries()).toEqual([{ q: "", limit: "50" }]);
    expect(vi.mocked(api.get).mock.calls.every(([p]) => !String(p).includes("/batches"))).toBe(
      true,
    );
    expect(field("Instruction")).toBeTruthy();
    expect(field("Result field 1 name")).toBeTruthy();
  });

  it("searches the agents on the server as one types, debounced", async () => {
    await openEditor();
    await add("Agent");
    await waitFor(() => expect(cards("Agent")).toContain("Writer"));
    typeInto("Agent search", "w");
    typeInto("Agent search", "wri");
    await waitFor(() => expect(cards("Agent")).toEqual(["Writer"]));
    // Only the settled text reached the server, never each keystroke.
    expect(startableQueries()).toEqual([
      { q: "", limit: "50" },
      { q: "wri", limit: "50" },
    ]);
  });

  it("keeps the chosen agent's name when a search no longer finds it", async () => {
    await openEditor();
    await add("Agent");
    await pickAgent("Researcher");
    typeInto("Agent search", "wri");
    await waitFor(() => expect(cards("Agent")).toEqual(["Researcher", "Writer"]));
    const chosen = within(inspector()).getByRole("radio", { checked: true });
    expect(chosen.getAttribute("aria-label")).toBe("Researcher");
  });

  it("asks an approval stage for department, title, detail and expiry", async () => {
    await openEditor();
    await add("Approval");
    await waitFor(() => expect(cards("Department")).toEqual(["Sales", "Finance"]));
    expect(field("Title")).toBeTruthy();
    expect(field("Detail")).toBeTruthy();
    expect((field("Expires after (hours)") as HTMLInputElement).value).toBe("72");
  });

  it("inserts start data and an earlier agent stage's result fields as placeholders", async () => {
    await openEditor();
    await add("Agent", "research");
    typeInto("Result field 1 name", "score");
    // A stage cannot read its own result.
    expect(chipFor("research › score")).toBeNull();
    await add("Agent");
    fireEvent.click(chipFor("research › score")!);
    const instruction = field("Instruction") as HTMLTextAreaElement;
    expect(instruction.value).toBe("{{stages.research.result.score}}");
    typeInto("Start data field", "budget_eur");
    fireEvent.click(within(inspector()).getByRole("button", { name: "Insert" }));
    expect((field("Instruction") as HTMLTextAreaElement).value).toContain("{{budget_eur}}");
  });

  it("lets a stage wait for any or all of earlier stages' outcomes and publishes that", async () => {
    vi.mocked(api.post).mockResolvedValue({
      id: "v1",
      flowId: "f1",
      name: "lead-check",
      semver: "1.0.0",
    });
    await openEditor();
    await add("Agent", "research");
    await pickAgent();
    typeInto("Instruction", "Rate {{company}}");
    typeInto("Result field 1 name", "score");

    await add("Approval", "ok");
    await pickDepartment("Department", "Finance");
    typeInto("Title", "Go?");
    const outcomes = within(inspector())
      .getAllByRole("checkbox")
      .map((c) => c.getAttribute("aria-label"));
    expect(outcomes).toEqual(["research.completed", "research.failed", "research.skipped"]);
    fireEvent.click(within(inspector()).getByRole("checkbox", { name: "research.completed" }));
    fireEvent.click(within(inspector()).getByRole("checkbox", { name: "research.failed" }));
    fireEvent.click(within(inspector()).getByRole("radio", { name: "All of them" }));

    await fillBasics();
    const body = await publish();
    expect(body.spec).toMatchObject({
      id: "lead-check",
      version: "1.0.0",
      trigger: { event: "work.requested", from_department_id: "d-sales" },
      stages: [
        {
          id: "research",
          kind: "agent",
          agent: {
            agent_id: "a-ready",
            instruction: "Rate {{company}}",
            result_fields: [{ name: "score", description: "", type: "string" }],
          },
        },
        {
          id: "ok",
          kind: "approval",
          after_all: ["research.completed", "research.failed"],
          approval: {
            department_id: "d-finance",
            title: "Go?",
            detail: "",
            expires_after_hours: 72,
          },
        },
      ],
    });
    expect(body.spec.stages[0]).not.toHaveProperty("after");
    expect(body.spec.stages[1]).not.toHaveProperty("after");
  });

  it("lets an agent stage return a list and publishes its item fields", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "x", semver: "1.0.0" });
    await openEditor();
    await add("Agent", "assess");
    await pickAgent();
    typeInto("Instruction", "List the lines");
    typeInto("Result field 1 name", "positions");
    typeInto("Result field 1 type", "list");
    typeInto("Result field 1, item field 1 name", "a.b");
    await fillBasics();
    // Held before the server is asked.
    expect(publishButton().disabled).toBe(true);
    expect(problemsText()).toContain("'.'");

    await select("assess");
    typeInto("Result field 1, item field 1 name", "article");
    const body = await publish();
    expect(body.spec).toMatchObject({
      stages: [
        {
          agent: {
            result_fields: [
              {
                name: "positions",
                type: "list",
                item_fields: [{ name: "article", description: "", type: "string" }],
              },
            ],
          },
        },
      ],
    });
  });

  it("publishes a single 'any of' outcome as a plain after", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "x", semver: "1.0.0" });
    await openEditor();
    await add("Handoff", "handoff");
    await pickDepartment("To department", "Finance");
    await add("Approval");
    await pickDepartment("Department", "Finance");
    typeInto("Title", "Go?");
    fireEvent.click(within(inspector()).getByRole("checkbox", { name: "handoff.completed" }));
    await fillBasics();
    const body = await publish();
    expect(body.spec.stages[0]).toMatchObject({ id: "handoff", kind: "handoff" });
    expect(body.spec.stages[1]).toMatchObject({ after: "handoff.completed" });
  });

  it("puts placeholders into an approval's title when the title has the focus", async () => {
    await openEditor();
    await add("Approval");
    fireEvent.focus(field("Title"));
    typeInto("Start data field", "customer");
    fireEvent.click(within(inspector()).getByRole("button", { name: "Insert" }));
    expect((field("Title") as HTMLInputElement).value).toBe("{{customer}}");
    expect((field("Detail") as HTMLTextAreaElement).value).toBe("");
  });

  it("builds a condition from an earlier result and publishes it", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "x", semver: "1.0.0" });
    await openEditor();
    await add("Agent", "research");
    await pickAgent();
    typeInto("Instruction", "Rate");
    typeInto("Result field 1 name", "score");
    await add("Approval");
    await pickDepartment("Department", "Finance");
    typeInto("Title", "Go?");

    openAdvanced();
    // The field from the data the stage may read: no path typed.
    const fieldOptions = within(field("Condition field"))
      .getAllByRole("option")
      .map((o) => o.textContent);
    expect(fieldOptions).toContain("research › score");
    typeInto("Condition field", "stages.research.result.score");
    expect(field("Condition comparison")).toBeTruthy();
    typeInto("Condition comparison", ">");
    typeInto("Condition value", "3");
    await fillBasics();

    const body = await publish();
    expect(body.spec.stages[1].condition).toBe("$.stages.research.result.score > 3");
    // An empty condition is left out.
    expect(body.spec.stages[0]).not.toHaveProperty("condition");
  });

  it("shows which agents a publish was refused for, by name", async () => {
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("refused", 403, {
        detail: {
          error: "agents_not_startable",
          message: "You may not start every agent this flow runs",
          agents: [{ agentId: "a-ready", reason: "Researcher belongs to Pia's department" }],
        },
      }),
    );
    await openEditor();
    await add("Agent");
    await pickAgent();
    typeInto("Instruction", "Go");
    typeInto("Result field 1 name", "x");
    await fillBasics();
    await publish();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("You may not start every agent this flow runs");
    expect(alert.textContent).toContain("Researcher: Researcher belongs to Pia's department");
  });

  it("shows which approval department was refused", async () => {
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("refused", 400, {
        detail: {
          error: "approval_department_unusable",
          message: "stage 'approval': The department 'Old' was archived",
          stages: [{ stageId: "approval", reason: "The department 'Old' was archived" }],
        },
      }),
    );
    await openEditor();
    await add("Approval", "approval");
    await pickDepartment("Department", "Finance");
    typeInto("Title", "Go?");
    await fillBasics();
    await publish();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Stage 'approval': The department 'Old' was archived");
  });
});

describe("Stage inspector: for-each stages", () => {
  /** An agent stage `assess` returning a list `positions` of {article}. */
  async function listStage() {
    await add("Agent", "assess");
    await pickAgent();
    typeInto("Instruction", "List the lines");
    typeInto("Result field 1 name", "positions");
    typeInto("Result field 1 type", "list");
    typeInto("Result field 1, item field 1 name", "article");
    fireEvent.click(within(inspector()).getByRole("button", { name: "Add field" }));
    typeInto("Result field 2 name", "summary");
  }

  it("authors a for-each stage over an earlier list and publishes it", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "x", semver: "1.0.0" });
    await openEditor();
    await listStage();
    await add("For each item", "price");
    await pickAgent("Writer");

    // Only the list field of the earlier stage, and start data.
    expect(
      within(field("Items"))
        .getAllByRole("option")
        .map((o) => (o as HTMLOptionElement).value),
    ).toEqual(["", "stages.assess.result.positions", "__start__"]);
    typeInto("Items", "stages.assess.result.positions");

    // The item chips follow the chosen source.
    fireEvent.click(chipFor("Item › article")!);
    expect((field("Instruction") as HTMLTextAreaElement).value).toBe("{{item.article}}");
    // The list type is not offered for a for-each stage's own fields.
    expect(
      within(field("Result field 1 type")).queryByRole("option", { name: /list/i }),
    ).toBeNull();
    typeInto("Result field 1 name", "price");
    typeInto("Retries", "2");
    typeInto("Time limit (minutes)", "30");
    const tokens = field("Max tokens per item") as HTMLInputElement;
    // Empty shows the default, which the server applies.
    expect(tokens.placeholder).toBe("400000");
    typeInto("Max tokens per item", "250000");

    // Not yet waiting for its source: held before the server is asked.
    await fillBasics();
    expect(publishButton().disabled).toBe(true);
    expect(problemsText()).toContain("wait for 'assess'");

    await select("price");
    fireEvent.click(within(inspector()).getByRole("checkbox", { name: "assess.completed" }));
    const body = await publish();
    expect(body.spec.stages[1]).toEqual({
      id: "price",
      kind: "for_each",
      after: "assess.completed",
      for_each: {
        agent_id: "a-writer",
        items: "stages.assess.result.positions",
        instruction: "{{item.article}}",
        result_fields: [{ name: "price", description: "", type: "string" }],
        retries: 2,
        max_tokens_per_item: 250000,
        timeout_minutes: 30,
      },
    });
  });

  it("follows a renamed source, and shows one gone as a stale, unselectable choice", async () => {
    await openEditor();
    await listStage();
    await add("For each item", "price");
    typeInto("Items", "stages.assess.result.positions");
    // A rename takes the items along.
    await select("assess");
    rename("check");
    await select("price");
    expect((field("Items") as HTMLSelectElement).value).toBe("stages.check.result.positions");
    // A list field renamed is no longer there to pick.
    await select("check");
    typeInto("Result field 1 name", "lines");
    await select("price");
    const items = field("Items") as HTMLSelectElement;
    const stale = within(items).getByRole("option", {
      name: "stages.check.result.positions (no longer a list)",
    }) as HTMLOptionElement;
    expect(stale.disabled).toBe(true);
    expect(items.value).toBe("stages.check.result.positions");
    expect(within(items).getByRole("option", { name: "check › lines" }));
  });

  it("runs over a start data field and offers {{item}}", async () => {
    await openEditor();
    await add("For each item");
    typeInto("Items", "__start__");
    typeInto("Items start data field", "lines");
    fireEvent.click(chipFor("Item › the item")!);
    expect((field("Instruction") as HTMLTextAreaElement).value).toBe("{{item}}");
    expect(within(inspector()).queryAllByRole("button", { name: /^Item › / })).toHaveLength(1);
  });

  it("offers a for-each stage's counts to later conditions and texts", async () => {
    await openEditor();
    await add("For each item", "fe");
    await add("Agent");
    for (const f of ["done", "failed", "total", "rows"]) {
      expect(chipFor(`fe › ${f}`)).toBeTruthy();
    }
    fireEvent.click(chipFor("fe › rows")!);
    expect((field("Instruction") as HTMLTextAreaElement).value).toBe("{{stages.fe.result.rows}}");
    // A condition compares the counts, not the table.
    openAdvanced();
    const conditionFields = within(field("Condition field"))
      .getAllByRole("option")
      .map((o) => (o as HTMLOptionElement).value);
    expect(conditionFields).toContain("stages.fe.result.failed");
    expect(conditionFields).not.toContain("stages.fe.result.rows");
  });
});

describe("Stage inspector: repeats", () => {
  /** draft (agent) -> finance (approval, after draft.completed); audit
   *  (agent) starts with the run. */
  async function threeStages() {
    await openEditor();
    await add("Agent", "draft");
    await add("Approval", "finance");
    fireEvent.click(within(inspector()).getByRole("checkbox", { name: "draft.completed" }));
    await add("Agent", "audit");
  }
  const options = (label: string) => {
    openAdvanced();
    return within(field(label))
      .getAllByRole("option")
      .map((o) => (o as HTMLOptionElement).value);
  };
  /** A `{{repeat.*}}` chip, by its path. */
  const chip = (path: string) => chipFor(`Repeat › ${path.slice("repeat.".length)}`);

  it("offers going back only where an earlier stage runs before, on its outcomes", async () => {
    await threeStages();
    // Nothing runs before draft or audit: no repeat to offer there.
    expect(within(inspector()).queryByLabelText("Go back")).toBeNull();
    await select("draft");
    expect(within(inspector()).queryByLabelText("Go back")).toBeNull();
    await select("finance");
    expect(within(inspector()).queryByLabelText("Go back to")).toBeNull();
    fireEvent.click(field("Go back"));
    expect(within(inspector()).getByText("Go back on…")).toBeTruthy();
    expect(options("Go back to")).toEqual(["draft"]);
    expect(options("Go back when")).toEqual(["approved", "rejected"]);
    expect((field("Go back when") as HTMLSelectElement).value).toBe("rejected");
    const max = field("Go back at most (times)") as HTMLInputElement;
    expect([max.value, max.min, max.max]).toEqual(["3", "1", "5"]);
  });

  it("offers the {{repeat.*}} chips only to stages inside the round set", async () => {
    await threeStages();
    await select("draft");
    expect(chip("repeat.reason")).toBeNull();
    await select("finance");
    fireEvent.click(field("Go back"));
    for (const path of ["repeat.reason", "repeat.round", "repeat.previous"]) {
      expect(chip(path)).toBeTruthy();
    }
    await select("audit");
    expect(chip("repeat.reason")).toBeNull();
    await select("draft");
    fireEvent.click(chip("repeat.reason")!);
    expect((field("Instruction") as HTMLTextAreaElement).value).toBe("{{repeat.reason}}");
    // Turned off again: no round set, no chips.
    await select("finance");
    fireEvent.click(field("Go back"));
    await select("draft");
    expect(chip("repeat.reason")).toBeNull();
  });

  it("publishes the rule on its stage only", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "x", semver: "1.0.0" });
    await threeStages();
    for (const id of ["draft", "audit"]) {
      await select(id);
      await pickAgent();
      typeInto("Instruction", "Write");
      typeInto("Result field 1 name", "text");
    }
    await select("finance");
    await pickDepartment("Department", "Finance");
    typeInto("Title", "Go?");
    fireEvent.click(field("Go back"));
    typeInto("Go back at most (times)", "2");
    await fillBasics();
    const body = await publish();
    const byId = (id: string) => body.spec.stages.find((s) => s.id === id)!;
    expect(byId("finance")).toMatchObject({
      repeat: { back_to: "draft", when: "rejected", max: 2 },
    });
    expect(byId("draft")).not.toHaveProperty("repeat");
    expect(byId("audit")).not.toHaveProperty("repeat");
  });

  it("holds the publish when a kind change leaves the repeat without its edge", async () => {
    await threeStages();
    await select("finance");
    fireEvent.click(field("Go back"));
    expect(chip("repeat.reason")).toBeTruthy();
    // draft.completed stays ticked, but an approval never ends completed.
    await select("draft");
    await setKind("Approval");
    await select("finance");
    const message =
      "Go back only to a stage this one waits for (Starts after), directly or through others.";
    expect(within(inspector()).getByText(message)).toBeTruthy();
    expect(problemsText()).toContain("go back only");
    expect(chip("repeat.reason")).toBeNull();
    // Ticking the outcome it has now repairs it.
    fireEvent.click(within(inspector()).getByRole("checkbox", { name: "draft.approved" }));
    await waitFor(() => expect(problemsText()).not.toContain("go back only"));
    expect(chip("repeat.reason")).toBeTruthy();
  });

  it("refuses a max outside 1 to 5 before publishing", async () => {
    await threeStages();
    await select("finance");
    fireEvent.click(field("Go back"));
    typeInto("Go back at most (times)", "9");
    expect(within(inspector()).getByText("Go back 1 to 5 times.")).toBeTruthy();
  });
});

describe("Stage inspector: handoff types", () => {
  /** The caller may read handoff types and manage flows (owner choice), and these are registered. */
  function registered(names: string[]) {
    const base = vi.mocked(api.get).getMockImplementation()!;
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/governance") return { callerPermissions: ["handoff:view", "flow:manage"] };
      if (path === "/handoff-types")
        return names.map((name, i) => ({ id: `ht${i}`, name, classification: "internal" }));
      return base(path);
    });
  }
  const problems = () => ({ textContent: problemsText() });

  it("picks the type from the registered ones and publishes it", async () => {
    registered(["kunde.onboarding", "it.access"]);
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "x", semver: "1.0.0" });
    await openEditor();
    await add("Handoff", "handover");
    await pickDepartment("To department", "Finance");
    const picker = field("Handoff type");
    await waitFor(() => within(picker).getByRole("option", { name: "it.access" }));
    expect(picker.tagName).toBe("SELECT");
    typeInto("Handoff type", "it.access");
    await fillBasics();
    const body = await publish();
    expect(body.spec.stages[0]).toMatchObject({ handoff: { type: "it.access" } });
  });

  it("keeps a type nobody registered shown, and holds publishing until another is picked", async () => {
    registered(["it.access"]);
    await openEditor();
    // A new handoff stage starts at `work_item`, which this tenant lacks.
    await add("Handoff", "handover");
    await pickDepartment("To department", "Finance");
    await fillBasics();
    await waitFor(() =>
      expect(problems().textContent).toContain(
        "handover: the handoff type 'work_item' is not registered; pick one that is.",
      ),
    );
    await select("handover");
    const picker = field("Handoff type") as HTMLSelectElement;
    expect(picker.value).toBe("work_item");
    expect(within(picker).getByRole("option", { name: "work_item (not registered)" })).toBeTruthy();
    expect(publishButton().disabled).toBe(true);
    typeInto("Handoff type", "it.access");
    await waitFor(() => expect(problems().textContent).not.toContain("not registered"));
  });

  it("lets the type be typed when the types cannot be read, raising nothing about it", async () => {
    await openEditor();
    await add("Handoff", "handover");
    expect(field("Handoff type").tagName).toBe("INPUT");
    typeInto("Handoff type", "anything.goes");
    await fillBasics();
    expect(problems().textContent).not.toContain("not registered");
    expect(api.get).not.toHaveBeenCalledWith("/handoff-types");
  });

  it("says which stage names a type the server does not know", async () => {
    vi.mocked(api.post).mockRejectedValue(
      new ApiError("refused", 400, {
        detail: {
          error: "unknown_handoff_type",
          message: "stage 'handover': unknown handoff type 'gone'",
          stages: [{ stageId: "handover", type: "gone" }],
        },
      }),
    );
    await openEditor();
    await add("Handoff", "handover");
    await pickDepartment("To department", "Finance");
    typeInto("Handoff type", "gone");
    await fillBasics();
    await publish();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("not registered");
    expect(alert.textContent).toContain("Stage 'handover': gone");
  });
});

describe("Stage inspector: sections", () => {
  /** The sections' headings, and whether each is open. */
  const sections = () =>
    Array.from(inspector().querySelectorAll<HTMLElement>("[data-section] h3 button")).map((b) => [
      b.textContent,
      b.getAttribute("aria-expanded"),
    ]);
  /** The section a field (by label) is in. */
  const sectionOf = (label: string) =>
    field(label).closest<HTMLElement>("[data-section]")?.dataset.section;

  it("groups each kind's fields into who, task, result and a folded advanced", async () => {
    await openEditor();
    await add("Agent");
    expect(sections()).toEqual([
      ["Who", "true"],
      ["Task", "true"],
      ["Result", "true"],
      ["Advanced", "false"],
    ]);
    expect(sectionOf("Agent search")).toBe("who");
    expect(sectionOf("Instruction")).toBe("task");
    expect(sectionOf("Result field 1 name")).toBe("result");
    for (const label of ["Retries", "Time limit (minutes)", "Stage id"]) {
      expect(sectionOf(label)).toBe("advanced");
      expect(field(label).closest("[hidden]")).toBeTruthy();
    }
    rename("research");
    expect(field("Stage id").closest("[hidden]")).toBeNull();
    expect(within(inspector()).getByRole("combobox", { name: "Condition field" })).toBeTruthy();

    await add("For each item");
    expect(sections().map(([name]) => name)).toEqual(["Who", "Task", "Result", "Advanced"]);
    expect(sectionOf("Items")).toBe("task");
    expect(sectionOf("Max tokens per item")).toBe("advanced");

    await add("Approval");
    expect(sections().map(([name]) => name)).toEqual(["Who", "Task", "Result", "Advanced"]);
    expect(sectionOf("Title")).toBe("task");
    expect(sectionOf("Expires after (hours)")).toBe("result");
    // Waiting for earlier stages is part of the task.
    expect(
      within(inspector())
        .getByRole("checkbox", { name: "research.completed" })
        .closest("[data-section]"),
    ).toHaveProperty("dataset.section", "task");

    await add("Handoff");
    // A handoff hands back nothing of its own.
    expect(sections().map(([name]) => name)).toEqual(["Who", "Task", "Advanced"]);
    expect(sectionOf("Handoff type")).toBe("who");
    expect(
      screen.getByTestId("payload-map").closest<HTMLElement>("[data-section]")?.dataset.section,
    ).toBe("task");
  });

  it("has no kind picker; the header's menu changes the kind", async () => {
    await openEditor();
    await add("Agent");
    expect(within(inspector()).queryByLabelText("Kind")).toBeNull();
    const title = screen.getByLabelText("Stage title") as HTMLInputElement;
    expect(title.maxLength).toBe(80);
    await setKind("Approval");
    await waitFor(() => expect(within(inspector()).queryByLabelText("Detail")).toBeTruthy());
  });
});

describe("Stage inspector: available data", () => {
  /** Put the cursor of the field `label` at `at`. */
  function cursorAt(label: string, at: number) {
    const el = field(label) as HTMLInputElement | HTMLTextAreaElement;
    el.focus();
    el.setSelectionRange(at, at);
  }

  it("inserts at the cursor of the instruction, grouped by where the data comes from", async () => {
    await openEditor();
    await add("Agent", "research");
    typeInto("Result field 1 name", "score");
    await add("Agent", "write");
    await waitFor(() =>
      expect(within(inspector()).getByRole("group", { name: "Available data" })).toBeTruthy(),
    );
    // research has no title: it is named by its id.
    expect(chipFor("research › score")?.getAttribute("title")).toBe(
      "{{stages.research.result.score}}",
    );
    typeInto("Instruction", "Rate  now");
    cursorAt("Instruction", 5);
    fireEvent.click(chipFor("research › score")!);
    expect((field("Instruction") as HTMLTextAreaElement).value).toBe(
      "Rate {{stages.research.result.score}} now",
    );
    // What the flow already reads of the start data is offered too.
    typeInto("Instruction", "For {{customer}}: ");
    cursorAt("Instruction", 18);
    fireEvent.click(chipFor("Start › customer")!);
    expect((field("Instruction") as HTMLTextAreaElement).value).toBe(
      "For {{customer}}: {{customer}}",
    );
    // A titled stage's group is named by its title.
    await select("research");
    fireEvent.change(screen.getByLabelText("Stage title"), { target: { value: "Research" } });
    await select("write");
    expect(chipFor("Research › score")).toBeTruthy();
  });

  it("inserts into an approval's title or detail, whichever was written in last", async () => {
    await openEditor();
    await add("Approval");
    typeInto("Detail", "Check  please");
    cursorAt("Detail", 6);
    fireEvent.focus(field("Detail"));
    typeInto("Start data field", "customer");
    fireEvent.click(within(inspector()).getByRole("button", { name: "Insert" }));
    expect((field("Detail") as HTMLTextAreaElement).value).toBe("Check {{customer}} please");
    fireEvent.focus(field("Title"));
    fireEvent.click(chipFor("Start › customer")!);
    expect((field("Title") as HTMLInputElement).value).toBe("{{customer}}");
  });

  it("inserts $. paths into a handoff's payload source", async () => {
    await openEditor();
    await add("Agent", "rate");
    typeInto("Result field 1 name", "amount");
    await add("Handoff");
    const map = within(screen.getByTestId("payload-map"));
    // Only what has ended when the handoff fires: rate, once it waits for it.
    expect(map.queryByRole("button", { name: "rate › amount" })).toBeNull();
    fireEvent.click(within(inspector()).getByRole("checkbox", { name: "rate.completed" }));
    // No source yet: a new row named after the field.
    fireEvent.click(map.getByRole("button", { name: "rate › amount" }));
    expect((map.getByLabelText("Payload field 1") as HTMLInputElement).value).toBe("amount");
    expect((map.getByLabelText("Payload field 1 source") as HTMLInputElement).value).toBe(
      "$.stages.rate.result.amount",
    );
    const source = map.getByLabelText("Payload field 1 source") as HTMLInputElement;
    fireEvent.change(source, { target: { value: "" } });
    fireEvent.focus(source);
    fireEvent.change(map.getByLabelText("Payload start data field"), {
      target: { value: "customer" },
    });
    fireEvent.click(map.getByRole("button", { name: "Insert into payload" }));
    expect((map.getByLabelText("Payload field 1 source") as HTMLInputElement).value).toBe(
      "$.customer",
    );
  });

  it("follows the source written in last when a row above it goes", async () => {
    await openEditor();
    await add("Handoff");
    const map = within(screen.getByTestId("payload-map"));
    for (const [i, name] of ["a", "b"].entries()) {
      fireEvent.click(map.getByRole("button", { name: "Add payload field" }));
      fireEvent.change(map.getByLabelText(`Payload field ${i + 1}`), { target: { value: name } });
    }
    fireEvent.focus(map.getByLabelText("Payload field 2 source"));
    fireEvent.click(map.getByRole("button", { name: "Remove payload field 1" }));
    fireEvent.change(map.getByLabelText("Payload start data field"), {
      target: { value: "customer" },
    });
    fireEvent.click(map.getByRole("button", { name: "Insert into payload" }));
    // Into b's source, now the first row's; no row added.
    expect((map.getByLabelText("Payload field 1") as HTMLInputElement).value).toBe("b");
    expect((map.getByLabelText("Payload field 1 source") as HTMLInputElement).value).toBe(
      "$.customer",
    );
    expect(map.queryByLabelText("Payload field 2")).toBeNull();
  });
});

describe("Stage inspector: condition builder", () => {
  /** A flow whose second stage has `condition`, opened in the editor. */
  function openWith(condition: string) {
    const spec = {
      id: "offer",
      version: "1.0.0",
      trigger: { from_department_id: "d-sales", event: "work.requested" },
      stages: [
        {
          id: "rate",
          kind: "agent",
          agent: {
            agent_id: "a-ready",
            instruction: "Rate {{region}}",
            result_fields: [{ name: "amount", description: "", type: "number" }],
          },
        },
        {
          id: "ok",
          kind: "approval",
          after: "rate.completed",
          condition,
          approval: { department_id: "d-finance", title: "Go?" },
        },
      ],
    };
    vi.mocked(api.post).mockResolvedValue({
      id: "v2",
      flowId: "f1",
      name: "offer",
      semver: "1.0.1",
    });
    render(
      <FlowEditor
        initial={editorDraftFromSpec(spec, null)}
        flowId="f1"
        semver="1.0.0"
        versionCount={1}
        publishedIds={["rate", "ok"]}
      />,
      { wrapper },
    );
    return spec;
  }
  const value = (label: string) => (field(label) as HTMLInputElement | HTMLSelectElement).value;
  const republished = async () => {
    fireEvent.click(publishButton());
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    return (vi.mocked(api.post).mock.calls[0][1] as { spec: { stages: { condition?: string }[] } })
      .spec.stages[1].condition;
  };

  it.each([
    ["$.stages.rate.result.amount > 5000", "stages.rate.result.amount", ">", "5000"],
    ['$.region == "EU"', "region", "==", "EU"],
    ["$.region != 'two words'", "region", "!=", "two words"],
    ["$.stages.rate.result.amount <= -1.5", "stages.rate.result.amount", "<=", "-1.5"],
    ["$.region == open", "region", "==", "open"],
  ])("shows %s in the builder and republishes it unchanged", async (condition, path, op, v) => {
    openWith(condition);
    await select("ok");
    openAdvanced();
    expect(within(inspector()).queryByLabelText("Condition")).toBeNull();
    expect(value("Condition field")).toBe(path);
    expect(value("Condition comparison")).toBe(op);
    expect(value("Condition value")).toBe(v);
    expect(await republished()).toBe(condition);
  });

  it("writes a typed number bare and a text quoted", async () => {
    openWith('$.region == "EU"');
    await select("ok");
    openAdvanced();
    typeInto("Condition value", "two words");
    typeInto("Condition comparison", "!=");
    expect(await republished()).toBe('$.region != "two words"');
  });

  it("keeps a value compared as text quoted, and makes a bare one a number", async () => {
    openWith('$.region == "EU"');
    await select("ok");
    openAdvanced();
    typeInto("Condition value", "5000");
    expect(await republished()).toBe('$.region == "5000"');
  });

  it("makes a bare value typed as a number a number", async () => {
    openWith("$.region == open");
    await select("ok");
    openAdvanced();
    typeInto("Condition value", "5000");
    expect(await republished()).toBe("$.region == 5000");
  });

  it("hands a value with both quotes to the text, as typed, saying why", async () => {
    openWith('$.region == "EU"');
    await select("ok");
    openAdvanced();
    typeInto("Condition value", `it's "x"`);
    expect(value("Condition")).toBe(`$.region == "it's "x""`);
    expect(within(inspector()).getByText(/fits no quote/)).toBeTruthy();
    // Fixed in the text, it stays text while typed into.
    typeInto("Condition", "$.region == 'its \"x\"'");
    expect(value("Condition")).toBe(`$.region == 'its "x"'`);
    expect(within(inspector()).queryByLabelText("Condition value")).toBeNull();
    expect(await republished()).toBe(`$.region == 'its "x"'`);
  });

  it("compares a start data field typed in by name", async () => {
    openWith("");
    await select("ok");
    openAdvanced();
    expect(value("Condition field")).toBe("");
    typeInto("Condition field", "__other__");
    // Nothing written until a field is named.
    expect(within(inspector()).queryByLabelText("Condition value")).toBeNull();
    typeInto("Condition start data field", "budget eur");
    expect(value("Condition start data field")).toBe("budgeteur");
    typeInto("Condition start data field", "budget_eur");
    typeInto("Condition comparison", ">");
    typeInto("Condition value", "1000");
    // Read by the flow now, it is offered among the start data.
    await select("rate");
    await select("ok");
    openAdvanced();
    expect(value("Condition field")).toBe("budget_eur");
    expect(
      within(field("Condition field"))
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toContain("Start › budget_eur");
    expect(await republished()).toBe("$.budget_eur > 1000");
  });

  it("leaves a condition the builder would rewrite as text, until asked", async () => {
    openWith("$.region  ==  EU");
    await select("ok");
    openAdvanced();
    expect(value("Condition")).toBe("$.region  ==  EU");
    const use = within(inspector()).getByRole("button", {
      name: "Use builder",
    }) as HTMLButtonElement;
    expect(use.disabled).toBe(false);
    fireEvent.click(use);
    expect(value("Condition value")).toBe("EU");
    expect(await republished()).toBe("$.region == EU");
  });

  it("keeps a condition it cannot read as text, unchanged", async () => {
    openWith("$.region == two words");
    await select("ok");
    openAdvanced();
    expect(value("Condition")).toBe("$.region == two words");
    const use = within(inspector()).getByRole("button", {
      name: "Use builder",
    }) as HTMLButtonElement;
    expect(use.disabled).toBe(true);
    // Its problem is said at the field.
    const at = field("Condition").closest<HTMLElement>("[data-field-key=condition]")!;
    expect(at.textContent).toContain("the value must be a number");
    typeInto("Condition", "$.region == 'two words'");
    // Readable now, but it stays the text being typed in.
    expect(value("Condition")).toBe("$.region == 'two words'");
    expect(use.disabled).toBe(false);
    expect(await republished()).toBe("$.region == 'two words'");
  });
});

describe("Stage inspector: problems at their fields", () => {
  it("shows each problem under its field and jumps to it from the list", async () => {
    await openEditor();
    await add("Agent");
    const agentField = inspector().querySelector<HTMLElement>("[data-field-key=agent]")!;
    expect(agentField.textContent).toContain("Pick an agent.");
    const instruction = inspector().querySelector<HTMLElement>("[data-field-key=instruction]")!;
    expect(instruction.textContent).toContain("Write the instruction.");

    fireEvent.click(document.getElementById("flow-problems")!);
    fireEvent.click(
      within(screen.getByTestId("flow-problems")).getByRole("button", {
        name: "stage-1: write the instruction.",
      }),
    );
    await waitFor(() => expect(document.activeElement).toBe(field("Instruction")));
  });

  it("counts the problems of a folded advanced section and opens it to show one", async () => {
    await openEditor();
    await add("Agent");
    openAdvanced();
    typeInto("Retries", "9");
    // Folded again: its heading says there is something to fix.
    fireEvent.click(within(inspector()).getByRole("button", { name: "Advanced" }));
    const advanced = within(inspector()).getByRole("button", { name: /^Advanced/ });
    expect(advanced.getAttribute("aria-expanded")).toBe("false");
    expect(advanced.textContent).toContain("1 to fix");
    fireEvent.click(document.getElementById("flow-problems")!);
    fireEvent.click(
      within(screen.getByTestId("flow-problems")).getByRole("button", {
        name: "stage-1: retries are 0 to 3.",
      }),
    );
    await waitFor(() => expect(document.activeElement).toBe(field("Retries")));
    expect(advanced.getAttribute("aria-expanded")).toBe("true");
    expect(inspector().querySelector("[data-field-key=retries]")?.textContent).toContain(
      "Retries are 0 to 3.",
    );
  });

  it("ties each problem to its control", async () => {
    await openEditor();
    await add("Agent");
    const instruction = field("Instruction");
    expect(instruction.getAttribute("aria-invalid")).toBe("true");
    const said = document.getElementById(instruction.getAttribute("aria-describedby")!);
    expect(said?.textContent).toBe("Write the instruction.");
    // The cards once the agents have loaded.
    const agents = await within(inspector()).findByRole("radiogroup", { name: "Agent" });
    await waitFor(() => expect(agents.getAttribute("aria-invalid")).toBe("true"));
    typeInto("Instruction", "Rate");
    expect(field("Instruction").getAttribute("aria-invalid")).toBeNull();
    expect(field("Instruction").getAttribute("aria-describedby")).toBeNull();
  });

  it("shows a stage's problems by its title", async () => {
    await openEditor();
    await add("Agent");
    fireEvent.change(screen.getByLabelText("Stage title"), { target: { value: "Rate the lead" } });
    fireEvent.click(document.getElementById("flow-problems")!);
    expect(
      within(screen.getByTestId("flow-problems")).getByRole("button", {
        name: "Rate the lead: pick an agent.",
      }),
    ).toBeTruthy();
  });
});

describe("a published flow's triggers", () => {
  const spec = {
    id: "offer",
    version: "1.0.0",
    trigger: { from_department_id: "d-sales", event: "work.requested" },
    stages: [
      {
        id: "rate",
        kind: "agent",
        agent: { agent_id: "a-ready", instruction: "Rate {{region}}", result_fields: [] },
      },
    ],
  };
  const mapped = {
    id: "t-1",
    flowId: "f1",
    kind: "webhook",
    name: null,
    enabled: true,
    status: "active",
    startData: { map: { kunde: "$.event.from" }, fixed: { quelle: "web" } },
  };

  function openPublished() {
    const plain = vi.mocked(api.get).getMockImplementation()!;
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/governance")
        return { callerPermissions: ["flow:view"], permissions: ["flow:view"] };
      if (path === "/flows/f1/triggers") return [mapped];
      return plain(path);
    });
    render(
      <FlowEditor
        initial={editorDraftFromSpec(spec, null)}
        flowId="f1"
        semver="1.0.0"
        versionCount={1}
        publishedIds={["rate"]}
      />,
      { wrapper },
    );
  }

  it("offers the fields they map and the event in Available data", async () => {
    openPublished();
    await select("rate");
    await waitFor(() => expect(chipFor("Start › kunde")).toBeTruthy());
    expect(chipFor("Start › quelle")).toBeTruthy();
    expect(chipFor("Start › region")).toBeTruthy();
    expect(chipFor("Event › from")).toBeTruthy();
    fireEvent.click(chipFor("Event › from")!);
    expect((field("Instruction") as HTMLTextAreaElement).value).toContain("{{event.from}}");
  });

  it("counts them at the start of the canvas and opens the Starts section", async () => {
    openPublished();
    const badge = await screen.findByTestId("flow-trigger-badge");
    expect(badge).toHaveTextContent("1");
    expect(badge).toHaveAccessibleName("1 trigger(s) start this flow: show them");
    fireEvent.click(badge);
    await waitFor(() =>
      expect(within(inspector()).getByRole("heading", { name: "Starts" })).toBeTruthy(),
    );
  });

  it("keeps the badge and the Add stage button apart, each clickable on its own", async () => {
    openPublished();
    const badge = await screen.findByTestId("flow-trigger-badge");
    const add = screen.getByRole("button", { name: "Add stage" });
    expect(badge.parentElement).toBe(add.parentElement);
    expect(badge).not.toHaveClass("absolute");
    expect(add).not.toHaveClass("absolute");
    fireEvent.keyDown(add, { key: "Enter" });
    await waitFor(() => expect(add).toHaveAttribute("aria-expanded", "true"));
    fireEvent.keyDown(document.activeElement ?? add, { key: "Escape" });
    fireEvent.click(badge);
    await waitFor(() =>
      expect(within(inspector()).getByRole("heading", { name: "Starts" })).toBeTruthy(),
    );
  });
});
