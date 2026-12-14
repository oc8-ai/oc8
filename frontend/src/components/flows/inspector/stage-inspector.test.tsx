// The inspector beside the canvas: a selected stage's fields, per kind, as
// the "New flow" dialog had them, and what publishing sends from them.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FlowEditor } from "@/components/flows/flow-editor";
import { emptyEditorDraft } from "@/components/flows/use-flow-editor";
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
  const input = field("Stage id");
  fireEvent.change(input, { target: { value: id } });
  fireEvent.blur(input);
}

async function select(id: string) {
  fireEvent.click(await node(id));
  await waitFor(() => expect((field("Stage id") as HTMLInputElement).value).toBe(id));
}

function setKind(kind: "Handoff" | "Agent" | "Approval" | "For each item") {
  const select = field("Kind");
  const option = within(select).getByRole("option", { name: kind }) as HTMLOptionElement;
  fireEvent.change(select, { target: { value: option.value } });
}

/** The flow's own fields: shown with no stage selected. */
async function fillBasics() {
  fireEvent.click(document.querySelector(".react-flow__pane")!);
  await waitFor(() => expect(within(inspector()).queryByLabelText("Flow id")).toBeTruthy());
  typeInto("Flow id", "Lead check");
  await waitFor(() => within(field("From department")).getByRole("option", { name: "Sales" }));
  typeInto("From department", "d-sales");
}

async function pickAgent(name = "Researcher") {
  const picker = field("Agent");
  const option = await waitFor(() => within(picker).getByRole("option", { name }));
  fireEvent.change(picker, { target: { value: (option as HTMLOptionElement).value } });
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
    const picker = field("Agent");
    await waitFor(() => expect(within(picker).getByRole("option", { name: "Researcher" })));
    expect(
      within(picker)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Select…", "Researcher", "Writer"]);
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
    const picker = field("Agent");
    await waitFor(() => within(picker).getByRole("option", { name: "Writer" }));
    typeInto("Agent search", "w");
    typeInto("Agent search", "wri");
    await waitFor(() =>
      expect(
        within(picker)
          .getAllByRole("option")
          .map((o) => o.textContent),
      ).toEqual(["Select…", "Writer"]),
    );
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
    const picker = field("Agent") as HTMLSelectElement;
    await waitFor(() => within(picker).getByRole("option", { name: "Writer" }));
    expect(picker.value).toBe("a-ready");
    expect(
      within(picker)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Select…", "Researcher", "Writer"]);
  });

  it("asks an approval stage for department, title, detail and expiry", async () => {
    await openEditor();
    await add("Approval");
    expect(field("Department")).toBeTruthy();
    expect(field("Title")).toBeTruthy();
    expect(field("Detail")).toBeTruthy();
    expect((field("Expires after (hours)") as HTMLInputElement).value).toBe("72");
  });

  it("inserts start data and an earlier agent stage's result fields as placeholders", async () => {
    await openEditor();
    await add("Agent", "research");
    typeInto("Result field 1 name", "score");
    // A stage cannot read its own result.
    expect(
      within(inspector()).queryByRole("button", { name: "{{stages.research.result.score}}" }),
    ).toBeNull();
    await add("Agent");
    fireEvent.click(
      within(inspector()).getByRole("button", { name: "{{stages.research.result.score}}" }),
    );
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
    typeInto("Department", "d-finance");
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
    typeInto("To department", "d-finance");
    await add("Approval");
    typeInto("Department", "d-finance");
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

  it("writes a condition from start data and earlier results and publishes it", async () => {
    vi.mocked(api.post).mockResolvedValue({ id: "v1", flowId: "f1", name: "x", semver: "1.0.0" });
    await openEditor();
    await add("Agent", "research");
    await pickAgent();
    typeInto("Instruction", "Rate");
    typeInto("Result field 1 name", "score");
    await add("Approval");
    typeInto("Department", "d-finance");
    typeInto("Title", "Go?");

    fireEvent.click(
      within(inspector()).getByRole("button", { name: "$.stages.research.result.score" }),
    );
    expect((field("Condition") as HTMLInputElement).value).toBe("$.stages.research.result.score");
    typeInto("Condition", "$.stages.research.result.score > ");
    typeInto("Condition start data field", "budget_eur");
    fireEvent.click(within(inspector()).getByRole("button", { name: "Insert into condition" }));
    expect((field("Condition") as HTMLInputElement).value).toBe(
      "$.stages.research.result.score > $.budget_eur",
    );
    // The server compares with a literal, never another path.
    typeInto("Condition", "$.stages.research.result.score > 3");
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
    typeInto("Department", "d-finance");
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
    fireEvent.click(within(inspector()).getByRole("button", { name: "{{item.article}}" }));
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
    expect(within(items).getByRole("option", { name: "stages.check.result.lines" }));
  });

  it("runs over a start data field and offers {{item}}", async () => {
    await openEditor();
    await add("For each item");
    typeInto("Items", "__start__");
    typeInto("Items start data field", "lines");
    fireEvent.click(within(inspector()).getByRole("button", { name: "{{item}}" }));
    expect((field("Instruction") as HTMLTextAreaElement).value).toBe("{{item}}");
    expect(within(inspector()).queryByRole("button", { name: /\{\{item\./ })).toBeNull();
  });

  it("offers a for-each stage's counts to later conditions and texts", async () => {
    await openEditor();
    await add("For each item", "fe");
    await add("Agent");
    for (const f of ["done", "failed", "total", "rows"]) {
      expect(within(inspector()).getByRole("button", { name: `{{stages.fe.result.${f}}}` }));
    }
    expect(within(inspector()).getByRole("button", { name: "$.stages.fe.result.failed" }));
    expect(
      within(inspector()).queryByRole("button", { name: "$.stages.fe.result.rows" }),
    ).toBeNull();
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
  const options = (label: string) =>
    within(field(label))
      .getAllByRole("option")
      .map((o) => (o as HTMLOptionElement).value);
  const chip = (path: string) => within(inspector()).queryByRole("button", { name: `{{${path}}}` });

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
    typeInto("Department", "d-finance");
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
    setKind("Approval");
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
  /** The caller may read handoff types, and these are registered. */
  function registered(names: string[]) {
    const base = vi.mocked(api.get).getMockImplementation()!;
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === "/governance") return { callerPermissions: ["handoff:view"] };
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
    typeInto("To department", "d-finance");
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
    typeInto("To department", "d-finance");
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
    typeInto("To department", "d-finance");
    typeInto("Handoff type", "gone");
    await fillBasics();
    await publish();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("not registered");
    expect(alert.textContent).toContain("Stage 'handover': gone");
  });
});
