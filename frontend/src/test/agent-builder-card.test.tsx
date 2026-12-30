import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api";
import type { AgentBuilderDTO } from "@/lib/agent-builder-api";
import { builderRefusalText } from "@/lib/agent-builder-api";

const m = vi.hoisted(() => ({
  card: undefined as unknown,
  error: false,
  apply: vi.fn(),
  request: vi.fn(),
  run: vi.fn(),
  navigate: vi.fn(),
  may: true,
  applyError: null as unknown,
  applyPending: false,
}));
vi.mock("@/lib/agent-builder-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/agent-builder-api")>()),
  useAgentBuilder: () => ({ data: m.card, isLoading: false, isError: m.error }),
  useApplyAgentBuilder: () => ({
    mutate: m.apply,
    isPending: m.applyPending,
    error: m.applyError,
  }),
  useRequestAgentBuilder: () => ({ mutate: m.request, isPending: false, error: null }),
}));
vi.mock("@/lib/hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/hooks")>()),
  useRunAgent: () => ({ mutate: m.run, isPending: false }),
}));
vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => m.may }));
vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => m.navigate,
  Link: ({ children }: { children: React.ReactNode }) => <a href="#agent">{children}</a>,
}));

import { AgentBuilderCard } from "@/components/conversation/agent-builder-card";

const draft: AgentBuilderDTO = {
  id: "p1",
  revision: 4,
  status: "draft",
  sessionId: "s1",
  departmentId: "d1",
  departmentName: "Buchhaltung",
  newDepartment: false,
  name: "Rechnungsprüfer",
  roleTitle: "Buchhaltung",
  mission: "Prüft jeden Morgen offene Rechnungen.",
  model: { id: "m1", label: "Mistral" },
  skills: [{ id: "s1", label: "Rechnungen prüfen" }],
  triggers: [
    {
      kind: "cron",
      cronExpression: "0 7 * * 1-5",
      timezone: "Europe/Berlin",
      eventSource: null,
      eventType: null,
      taskText: "Prüfe die offenen Rechnungen.",
    },
  ],
  systems: ["odoo"],
  basic: "vorsichtig",
  rules: [
    {
      id: "r1",
      connection: "odoo",
      tool: null,
      kind: null,
      state: "approval",
      text: "nur mit Freigabe",
      understoodAs: {
        de: "Alle Aktionen von odoo: mit Freigabe",
        en: "Every action of odoo: with approval",
      },
      check: "checkable",
      reason: null,
    },
    {
      id: "r2",
      connection: "odoo",
      tool: null,
      kind: null,
      state: null,
      text: "Sei nett zu Kunden",
      understoodAs: null,
      check: "uncheckable",
      reason: "not_understood",
    },
    {
      id: "r3",
      connection: "odoo",
      tool: null,
      kind: null,
      state: null,
      text: "höchstens 20 pro Tag",
      understoodAs: { de: "odoo: höchstens 20 pro Tag", en: "odoo: at most 20 a day" },
      check: "pending",
      reason: null,
    },
  ],
  expiresAt: "2026-11-16T09:00:00Z",
  mayCreate: true,
  mayRequest: true,
  readOnly: false,
  refusal: null,
  failedStep: null,
  failedReason: null,
  rejectedReason: null,
  agent: null,
  kind: "agent",
  board: null,
};

const boardDraft: AgentBuilderDTO = {
  ...draft,
  kind: "board",
  name: "",
  roleTitle: "",
  mission: "",
  model: null,
  skills: [],
  triggers: [],
  systems: [],
  rules: [],
  board: {
    boardId: null,
    mode: "create",
    title: "Umsatz",
    datasets: [
      { key: "sales", label: "Sales", grain: "day", fieldCount: 3 },
      { key: "stock", label: "Stock", grain: "moment", fieldCount: 1 },
    ],
    blockCount: 4,
  },
};

beforeEach(() => {
  m.apply.mockReset();
  m.request.mockReset();
  m.run.mockReset();
  m.navigate.mockReset();
  m.may = true;
  m.error = false;
  m.applyError = null;
  m.applyPending = false;
});

describe("AgentBuilderCard", () => {
  it("shows nothing of a proposal from a blocked system, and offers nothing", () => {
    m.card = { ...draft, name: "", mission: "", hiddenBecause: "blocked" };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(/gesperrt|blocked/);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("heading")).toBeNull();
  });

  it("reads a schedule without a zone as UTC", () => {
    m.card = { ...draft, triggers: [{ ...draft.triggers[0], timezone: null }] };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Every weekday at 7:00 (UTC)")).toBeInTheDocument();
  });

  it("shows what will be created and creates it", () => {
    m.card = draft;
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Rechnungsprüfer")).toBeInTheDocument();
    expect(screen.getByText("Buchhaltung", { selector: "dd" })).toBeInTheDocument();
    expect(screen.getByText("Mistral")).toBeInTheDocument();
    expect(screen.getByText("Rechnungen prüfen")).toBeInTheDocument();
    expect(screen.getByText("odoo")).toBeInTheDocument();
    // The schedule in plain words with the zone it runs in, not the cron.
    expect(screen.getByText("Every weekday at 7:00 (Europe/Berlin)")).toBeInTheDocument();
    expect(screen.queryByText(/0 7 \* \* 1-5/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create this agent" }));
    expect(m.apply).toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Send for approval" })).not.toBeInTheDocument();
  });

  it("shows each proposed rule with its status and what it was understood as", () => {
    m.card = draft;
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Careful", { selector: "dd" })).toBeInTheDocument();
    expect(screen.getByText("nur mit Freigabe")).toBeInTheDocument();
    expect(
      screen.getByText("Understood as Every action of odoo: with approval"),
    ).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "oc8 checks this" })).toHaveTextContent("✅");
    expect(
      screen.getByRole("img", {
        name: "Until it is clarified, everything on odoo needs approval",
      }),
    ).toHaveTextContent("⚠️");
    expect(screen.getByRole("img", { name: "Still being checked" })).toHaveTextContent("⏳");
    // Nothing is accepted until the person creates the agent.
    expect(m.apply).not.toHaveBeenCalled();
  });

  it("shows a read rule's state with the same pill as 'Was darf er?'", () => {
    m.card = draft;
    render(<AgentBuilderCard proposalId="p1" />);
    const list = screen.getByRole("list", { name: "Proposed rules" });
    // r1 reads as "with approval"; the unread and limit-only ones carry none.
    expect(within(list).getAllByText("With approval")).toHaveLength(1);
    expect(within(list).queryByText("Never")).toBeNull();
  });

  it("says what an unread rule on a system really does", () => {
    m.card = {
      ...draft,
      rules: [{ ...draft.rules[1], check: "pending", reason: "interpreter_unavailable" }],
    };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(
      screen.getAllByText("Until it is clarified, everything on odoo needs approval").length,
    ).toBeGreaterThan(0);
  });

  it("shows a rule oc8's never outranks as overridden, not checked", () => {
    m.card = { ...draft, rules: [{ ...draft.rules[0], overridden: true }] };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(
      screen.getByRole("img", { name: "Overridden: changes on odoo stay off" }),
    ).toHaveTextContent("⚠️");
    expect(screen.queryByRole("img", { name: "oc8 checks this" })).not.toBeInTheDocument();
  });

  it("says a rule is unread rather than overridden when it is both", () => {
    m.card = { ...draft, rules: [{ ...draft.rules[1], overridden: true }] };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(
      screen.getByRole("img", {
        name: "Until it is clarified, everything on odoo needs approval",
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Overridden/)).not.toBeInTheDocument();
  });

  it("lists every rule it removes and labels a replaced rule", () => {
    m.card = {
      ...draft,
      rules: [
        {
          ...draft.rules[0],
          replaces: {
            text: "Mails nur mit Freigabe",
            understoodAs: { de: "odoo: mit Freigabe", en: "odoo: with approval" },
          },
        },
      ],
      removedRules: [
        {
          ...draft.rules[1],
          id: "gone",
          text: "nie löschen",
          understoodAs: { de: "odoo: nie", en: "odoo: never" },
        },
      ],
    };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Replaces: odoo: with approval")).toBeInTheDocument();
    const removed = screen.getByRole("list", { name: "Removed" });
    expect(removed).toHaveTextContent("odoo: never");
  });

  it("says when the agent goes into a new department", () => {
    m.card = { ...draft, departmentId: null, departmentName: "Vertrieb", newDepartment: true };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("New department: Vertrieb", { selector: "dd" })).toBeInTheDocument();
  });

  it.each([403, 404])("says the preview is unavailable when the read fails (%i)", () => {
    m.card = undefined;
    m.error = true;
    const { container } = render(<AgentBuilderCard proposalId="p1" heading="What happens" />);
    expect(screen.getByText("Preview unavailable")).toBeInTheDocument();
    expect(screen.queryByText("What happens")).not.toBeInTheDocument();
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(container.querySelector(".animate-pulse")).toBeNull();
  });

  it("shows its heading once the card is there", () => {
    m.card = draft;
    render(<AgentBuilderCard proposalId="p1" readOnly heading="What happens" />);
    expect(screen.getByText("What happens")).toBeInTheDocument();
  });

  it("offers approval to a member who may not create", () => {
    m.card = { ...draft, mayCreate: false };
    render(<AgentBuilderCard proposalId="p1" />);
    fireEvent.click(screen.getByRole("button", { name: "Send for approval" }));
    expect(m.request).toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Create this agent" })).not.toBeInTheDocument();
  });

  it("says it is waiting while the approval is open", () => {
    m.card = { ...draft, status: "awaiting_approval", mayCreate: false, mayRequest: false };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Waiting for approval")).toBeInTheDocument();
    expect(screen.queryAllByRole("button", { name: /create|approval/i })).toHaveLength(0);
  });

  it("links the created agent and starts a test run", () => {
    m.card = {
      ...draft,
      status: "applied",
      mayCreate: false,
      mayRequest: false,
      agent: { id: "ag1", name: "Rechnungsprüfer", status: "stopped" },
    };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Created: Rechnungsprüfer")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Test now" }));
    expect(m.run).toHaveBeenCalledWith(
      { agentId: "ag1", task: "Prüfe die offenen Rechnungen." },
      expect.anything(),
    );
  });

  it("says the created agent waits for hiring approval", () => {
    m.card = {
      ...draft,
      status: "applied",
      mayCreate: false,
      mayRequest: false,
      agent: { id: "ag1", name: "Rechnungsprüfer", status: "pending_approval" },
    };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Created: Rechnungsprüfer")).toBeInTheDocument();
    expect(screen.getByText("Waiting for hiring approval")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Test now" })).not.toBeInTheDocument();
  });

  it("says so when the test run could not start", () => {
    m.run.mockImplementation((_vars: unknown, opts: { onError?: (e: Error) => void }) =>
      opts.onError?.(new ApiError("boom", 500)),
    );
    m.card = {
      ...draft,
      status: "applied",
      mayCreate: false,
      mayRequest: false,
      agent: { id: "ag1", name: "Rechnungsprüfer", status: "stopped" },
    };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Test now" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Could not start the test");
    expect(m.navigate).not.toHaveBeenCalled();
  });

  it("hides the test run without run:start", () => {
    m.may = false;
    m.card = {
      ...draft,
      status: "applied",
      agent: { id: "ag1", name: "Rechnungsprüfer", status: "stopped" },
    };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.queryByRole("button", { name: "Test now" })).not.toBeInTheDocument();
  });

  it("shows a rejection with its reason", () => {
    m.card = { ...draft, status: "rejected", rejectedReason: "Zu teuer" };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Rejected: Zu teuer")).toBeInTheDocument();
  });

  it("collapses a superseded proposal to one line", () => {
    m.card = { ...draft, status: "superseded" };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Replaced by a newer proposal")).toBeInTheDocument();
    expect(screen.queryByText("Rechnungsprüfer")).not.toBeInTheDocument();
  });

  it("offers a new proposal once expired", () => {
    const propose = vi.fn();
    m.card = { ...draft, status: "expired" };
    render(<AgentBuilderCard proposalId="p1" onPropose={propose} />);
    fireEvent.click(screen.getByRole("button", { name: "Propose again" }));
    expect(propose).toHaveBeenCalled();
  });

  it("reads only, in an approver's pane", () => {
    m.card = { ...draft, readOnly: true, mayCreate: false, mayRequest: false };
    render(<AgentBuilderCard proposalId="p1" readOnly />);
    expect(screen.queryAllByRole("button", { name: /create|approval/i })).toHaveLength(0);
  });

  it("says why a step failed, not only its number", () => {
    m.card = {
      ...draft,
      refusal: "step_failed",
      failedStep: 2,
      failedReason: "skill_requirements_missing",
    };
    render(<AgentBuilderCard proposalId="p1" />);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Step 3 could not be applied");
    expect(alert).toHaveTextContent("The skill needs a system this agent does not have");
    expect(alert).toHaveTextContent("Nothing was created.");
  });

  it("names why the last apply was refused", () => {
    m.card = { ...draft, refusal: "name_taken", failedStep: 0 };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent("That name is already taken.");
  });

  it("says so when the agent was already created", () => {
    m.card = draft;
    m.applyError = new ApiError("agent_builder:already_applied", 409);
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent("This agent was already created.");
  });

  it("shows the generic text for any other failure", () => {
    m.card = draft;
    m.applyError = new ApiError("boom", 500);
    const { unmount } = render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent("The agent was not created. Try again.");
    unmount();
    m.applyError = new TypeError("Failed to fetch");
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent("The agent was not created. Try again.");
  });

  it("prefers the refusal stored on the proposal over a client error", () => {
    m.card = { ...draft, refusal: "name_taken" };
    m.applyError = new ApiError("boom", 500);
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent("That name is already taken.");
  });

  it("disables the button while creating", () => {
    m.card = draft;
    m.applyPending = true;
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("button", { name: "Create this agent" })).toBeDisabled();
  });

  it("labels the applied and expired states", () => {
    m.card = { ...draft, status: "applied", mayCreate: false, agent: null };
    const { unmount } = render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("status")).toHaveTextContent("Created");
    unmount();
    m.card = { ...draft, status: "expired" };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByRole("status")).toHaveTextContent("Expired");
  });

  it("asks the copilot to propose again", () => {
    const propose = vi.fn();
    m.card = { ...draft, status: "expired" };
    render(<AgentBuilderCard proposalId="p1" onPropose={propose} />);
    fireEvent.click(screen.getByRole("button", { name: "Propose again" }));
    expect(propose).toHaveBeenCalledWith("/agent Please propose Rechnungsprüfer again.");
  });
});

describe("AgentBuilderCard for a dashboard", () => {
  it("renders a board-only proposal without agent fields", () => {
    m.card = boardDraft;
    render(<AgentBuilderCard proposalId="p1" />);
    const section = screen.getByRole("region", { name: "Dashboard" });
    expect(section).toHaveTextContent("Umsatz");
    expect(screen.getByText("sales · day · 3 fields")).toBeInTheDocument();
    expect(screen.getByText("stock · moment · 1 field")).toBeInTheDocument();
    expect(screen.getByText("4 blocks")).toBeInTheDocument();
    expect(screen.getByText("New")).toBeInTheDocument();
    expect(screen.getByText("Buchhaltung", { selector: "dd" })).toBeInTheDocument();
    // No agent rows: name, role, mission, model, skills, triggers.
    expect(screen.queryByText("When it works")).toBeNull();
    expect(screen.queryByText("Model")).toBeNull();
    expect(screen.queryByText("Skills")).toBeNull();
    expect(screen.queryByText("Mission")).toBeNull();
    expect(screen.queryByText("New agent")).toBeNull();
    expect(screen.queryByRole("button", { name: "Create this agent" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create this dashboard" }));
    expect(m.apply).toHaveBeenCalled();
  });

  it("marks a change to an existing dashboard", () => {
    m.card = { ...boardDraft, board: { ...boardDraft.board!, mode: "update", boardId: "b1" } };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Changed")).toBeInTheDocument();
    expect(screen.queryByText("New")).toBeNull();
  });

  it("shows the dashboard next to the agent an agent proposal creates", () => {
    m.card = { ...draft, board: boardDraft.board };
    render(<AgentBuilderCard proposalId="p1" />);
    expect(screen.getByText("Rechnungsprüfer")).toBeInTheDocument();
    expect(screen.getByText("Every weekday at 7:00 (Europe/Berlin)")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Dashboard" })).toHaveTextContent("Umsatz");
  });

  it("never says the agent was not created for a dashboard refusal", () => {
    m.card = { ...boardDraft, refusal: "failed" };
    render(<AgentBuilderCard proposalId="p1" />);
    const alert = screen.getByRole("alert");
    expect(alert).not.toHaveTextContent(/agent/i);
    expect(alert).toHaveTextContent("The dashboard was not saved. Try again.");
  });
});

/** A proposal with every text there can be, each with a word of its own. */
const everything = {
  ...draft,
  departmentName: "Neuabteilung",
  newDepartment: true,
  departmentGoal: "Zielworte",
  departmentIcon: "rakete",
  earlierMissions: ["Auftrag davor"],
  triggers: [
    draft.triggers[0],
    {
      kind: "event",
      cronExpression: null,
      timezone: null,
      eventSource: "zz_quelle",
      eventType: "zz_ereignis",
      taskText: "Aufgabe zwei",
      settings: [{ key: "k1", label: "Ordner", labelTranslations: {}, value: "Postfach" }],
      precondition: "Bedingung eins",
    },
    {
      kind: "event",
      cronExpression: null,
      timezone: null,
      eventSource: "zz_quelle",
      eventType: "zz_anderes",
      taskText: "Aufgabe drei",
      settings: [{ key: "k2", label: "Absender", labelTranslations: {}, value: "Nora" }],
      precondition: "Bedingung zwei",
    },
  ],
  narrowed: [{ key: "memory", value: '["nur_lesen"]' }],
  ownActions: [
    {
      id: "own1",
      label: "Eigenname",
      connection: "odoo",
      tool: "zz_tool",
      match: { weg: "wert" },
      check: "checkable",
      reason: null,
      understoodAs: { de: "Eigenname: zz_tool", en: 'Eigenname: zz_tool with weg = "wert"' },
    },
  ],
  board: {
    boardId: null,
    mode: "create",
    title: "Tafel eins",
    description: "Beschreibung eins",
    datasets: [
      {
        key: "ds_key",
        label: "Satzname",
        grain: "day",
        fieldCount: 1,
        fields: [{ key: "feld_key", label: "Feldname", type: "money", currency: "CHF" }],
      },
    ],
    blockCount: 1,
    blocks: [
      { type: "kpi", title: "Blocktitel", shows: ["ds_key.feld_key"], artifactRef: "artefakt-7" },
    ],
    restoresVersion: 12,
  },
  moreBoards: [
    {
      boardId: "b2",
      mode: "update",
      title: "Tafel zwei",
      description: "Beschreibung zwei",
      datasets: [],
      blockCount: 0,
      blocks: [],
      restoresVersion: null,
    },
  ],
} satisfies AgentBuilderDTO;

/** Codes and ids, which the card says in words or not at all. */
const NOT_TEXT = new Set([
  ...["id", "status", "sessionId", "departmentId", "kind", "state", "check", "reason", "mode"],
  ...["boardId", "expiresAt", "basic", "cronExpression", "type", "de"],
]);

function texts(value: unknown, key = ""): string[] {
  if (NOT_TEXT.has(key)) return [];
  if (typeof value === "string") return [value];
  if (Array.isArray(value)) return value.flatMap((each) => texts(each, key));
  if (value && typeof value === "object") {
    return Object.entries(value).flatMap(([name, each]) =>
      // A setting is named by its label, a match by what it was understood as.
      name === "key" && /^k\d$/.test(String(each)) ? [] : texts(each, name),
    );
  }
  return [];
}

describe("what is sent to a colleague", () => {
  // Fails for a text of `everything` without a place in the card. That the server sends all
  // of them is `test_builder_shown.py`; a new field has to be put into `everything` by hand.
  it.each([false, true])("is all in the card, for who sends and who decides (%s)", (readOnly) => {
    m.card = { ...everything, mayCreate: false, readOnly };
    const { container } = render(<AgentBuilderCard proposalId="p1" readOnly={readOnly} />);
    const shown = container.textContent ?? "";
    const all = texts(everything);
    expect(all.length).toBeGreaterThan(40);
    expect(all.filter((text) => !shown.includes(text))).toEqual([]);
    expect(shown).toContain("version 12");
    expect(screen.queryByRole("button", { name: "Send for approval" }) === null).toBe(readOnly);
  });

  it("says of every fold that there is text in it", () => {
    m.card = { ...everything, mission: "Zehn Worte" };
    const { container } = render(<AgentBuilderCard proposalId="p1" />);
    const folds = [...container.querySelectorAll("summary")].map((s) => s.textContent ?? "");
    expect(folds).toContain("Mission (10 characters of text)");
    expect(folds.filter((f) => f.startsWith("Task: "))).toHaveLength(3);
    for (const fold of folds) expect(fold).toMatch(/characters of text|with their titles/);
  });

  it("is sent as the card shows it", () => {
    m.card = { ...draft, mayCreate: false };
    render(<AgentBuilderCard proposalId="p1" />);
    fireEvent.click(screen.getByRole("button", { name: "Send for approval" }));
    expect(m.request).toHaveBeenCalledWith(4);
  });

  it("shows no empty fold to somebody who does not get the words", () => {
    const triggers = draft.triggers.map((tr) => ({ ...tr, taskText: "" }));
    m.card = { ...draft, triggers, mission: "", readOnly: true };
    const { container } = render(<AgentBuilderCard proposalId="p1" readOnly />);
    expect(container.querySelectorAll("summary")).toHaveLength(0);
  });
});

it("shows a trigger setting that is named and left empty", () => {
  const settings = [{ key: "k", label: "Ordner", labelTranslations: {}, value: "" }];
  m.card = { ...draft, triggers: [{ ...draft.triggers[0], kind: "event", settings }] };
  const { container } = render(<AgentBuilderCard proposalId="p1" />);
  expect(container.textContent).toContain("Ordner: ");
});

describe("builderRefusalText", () => {
  const t = (en: string) => en;
  const codes = [
    "name_taken",
    "department_unknown",
    "connection_not_allowed",
    "not_shown",
    "system_not_shown",
    "system_login_held",
    "system_limits_held",
    "model_not_allowed",
    "skill_not_allowed",
    "secret_value",
    "already_applied",
    "expired",
    "changed",
    "not_open",
    "superseded_concurrently",
    "step_failed",
    "something_else",
  ];
  it("has a distinct non-empty text for every code", () => {
    const texts = codes.map((c) => builderRefusalText(c, 1, t));
    for (const x of texts) expect(x).not.toBe("");
    expect(new Set(texts).size).toBe(codes.length);
  });
  it("numbers the failed step and tolerates none", () => {
    expect(builderRefusalText("step_failed", 2, t)).toContain("Step 3");
    expect(builderRefusalText("step_failed", null, t)).toContain("Step 1");
  });
  it("gives every step reason its own sentence, in German with du", () => {
    const reasons = [
      "skill_requirements_missing",
      "runtime_lacks_skills",
      "trigger_invalid",
      "trigger_needs_login",
      "model_manual_only",
      "system_outside_frame",
      "system_login_needed",
      "system_no_amount_limit",
    ];
    const de = (_en: string, de: string) => de;
    const texts = reasons.map((r) => builderRefusalText("step_failed", 0, t, r));
    expect(new Set(texts).size).toBe(reasons.length);
    for (const x of texts) expect(x).not.toBe(builderRefusalText("step_failed", 0, t));
    expect(builderRefusalText("step_failed", 0, de, "trigger_invalid")).toMatch(/Schritt 1/);
    expect(builderRefusalText("step_failed", 0, t, "unknown_reason")).toBe(
      builderRefusalText("step_failed", 0, t),
    );
  });
  it("explains a skill that needs a system when proposing", () => {
    expect(builderRefusalText("skill_needs_system", null, t)).toMatch(/skill needs a system/);
  });
  it("tells the approver to reject a dashboard that moved departments", () => {
    const de = (_en: string, de: string) => de;
    const text = builderRefusalText("department_changed", 0, t, null, "board");
    expect(text).toMatch(/moved to another department/);
    expect(text).toMatch(/Reject this request/);
    expect(builderRefusalText("department_changed", 0, de, null, "board")).toMatch(
      /Lehne diese Anfrage ab/,
    );
  });
  it("has its own text for every dashboard refusal", () => {
    const boardCodes = [
      "department_changed",
      "board_unknown",
      "agent_unknown",
      "agent_other_department",
      "board_version_unknown",
      "board_changed",
      "board_spec_invalid",
      "artifact_not_available",
      "board_builder_only",
    ];
    const fallback = builderRefusalText("something_else", null, t, null, "board");
    const texts = boardCodes.map((c) => builderRefusalText(c, null, t, null, "board"));
    expect(new Set(texts).size).toBe(boardCodes.length);
    for (const x of texts) expect(x).not.toBe(fallback);
    // A board code inside a failed step gets its sentence too.
    expect(builderRefusalText("step_failed", 0, t, "board_spec_invalid", "board")).toMatch(
      /layout/,
    );
    expect(fallback).not.toMatch(/agent/i);
  });
  it("asks to propose again when the dashboard changed since the proposal", () => {
    const de = (_en: string, de: string) => de;
    expect(builderRefusalText("step_failed", 0, t, "board_changed", "board")).toMatch(
      /^Step 1 could not be applied: The dashboard changed since this proposal\..*Nothing was saved\.$/,
    );
    expect(builderRefusalText("step_failed", 0, de, "board_changed", "board")).toMatch(
      /Das Dashboard hat sich seit diesem Vorschlag geändert/,
    );
  });
  it("says what a dashboard change may not do", () => {
    const de = (_en: string, de: string) => de;
    const additive = [
      "dataset_removed",
      "field_removed",
      "grain_changed",
      "field_type_changed",
      "currency_changed",
    ];
    const generic = builderRefusalText("step_failed", 0, t, null, "board");
    const texts = additive.map((r) => builderRefusalText("step_failed", 0, t, r, "board"));
    expect(new Set(texts).size).toBe(additive.length);
    for (const x of texts) {
      expect(x).not.toBe(generic);
      expect(x).toMatch(/^Step 1 could not be applied: .+ Nothing was saved\.$/);
    }
    expect(texts[1]).toContain("an existing field can't be removed");
    expect(texts[3]).toContain("A field's type can't change");
    expect(builderRefusalText("dataset_removed", null, t, null, "board")).toBe(
      "A dashboard change may only add datasets; an existing dataset can't be removed.",
    );
    expect(builderRefusalText("step_failed", 0, de, "currency_changed", "board")).toMatch(
      /Die Währung eines Felds kann sich nicht ändern/,
    );
  });
  it("names a concurrent replacement", () => {
    expect(builderRefusalText("superseded_concurrently", null, t)).toBe(
      "Replaced by a newer proposal meanwhile.",
    );
  });
});
