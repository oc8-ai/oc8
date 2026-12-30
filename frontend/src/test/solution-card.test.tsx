import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api";
import {
  solutionNeedsText,
  type SolutionDTO,
  type SolutionFlowTriggerDTO,
  type SolutionPartDTO,
} from "@/lib/solution-api";

const m = vi.hoisted(() => ({
  card: undefined as unknown,
  error: false,
  apply: vi.fn(),
  applyError: null as unknown,
  applyPending: false,
}));
vi.mock("@/lib/solution-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/solution-api")>()),
  useSolution: () => ({ data: m.card, isLoading: false, isError: m.error }),
  useApplySolution: () => ({ mutate: m.apply, isPending: m.applyPending, error: m.applyError }),
}));
vi.mock("@tanstack/react-router", () => ({
  Link: ({
    children,
    to,
    params,
    search,
  }: {
    children: React.ReactNode;
    to: string;
    params?: Record<string, string>;
    search?: Record<string, string>;
  }) => {
    let href = to;
    for (const [k, v] of Object.entries(params ?? {})) href = href.replace(`$${k}`, v);
    const query = new URLSearchParams(search ?? {}).toString();
    return <a href={query ? `${href}?${query}` : href}>{children}</a>;
  },
}));

import { SolutionCard } from "@/components/conversation/solution-card";

function part(
  p: Partial<SolutionPartDTO> & Pick<SolutionPartDTO, "key" | "kind">,
): SolutionPartDTO {
  return {
    title: "",
    detail: "",
    departmentId: null,
    departmentName: null,
    newDepartment: null,
    allowed: true,
    needs: null,
    message: null,
    dependsOn: [],
    blockedBy: [],
    unpublished: false,
    model: null,
    skills: [],
    triggers: [],
    warnings: [],
    editsFlow: false,
    flowId: null,
    stages: [],
    diff: null,
    stale: false,
    flowTriggers: [],
    ...p,
  };
}

function flowTrigger(
  tr: Partial<SolutionFlowTriggerDTO> & Pick<SolutionFlowTriggerDTO, "index" | "kind">,
): SolutionFlowTriggerDTO {
  return {
    name: null,
    cronExpression: null,
    timezone: null,
    eventSource: null,
    eventType: null,
    listener: null,
    source: null,
    refusal: null,
    needs: null,
    message: null,
    status: null,
    reason: null,
    ...tr,
  };
}

const withTriggers = (triggers: SolutionFlowTriggerDTO[]): SolutionPartDTO[] =>
  parts.map((p) => (p.key === "flow" ? { ...p, flowTriggers: triggers } : p));

const parts: SolutionPartDTO[] = [
  part({ key: "sales", kind: "department", title: "Vertrieb", detail: "Verkauft" }),
  part({
    key: "writer",
    kind: "agent",
    title: "Angebotsschreiber",
    detail: "Angebote",
    newDepartment: "sales",
    dependsOn: ["sales"],
    model: "Mistral",
    skills: ["Angebote prüfen"],
    triggers: [
      {
        kind: "cron",
        cronExpression: "0 7 * * 1-5",
        timezone: "Europe/Berlin",
        eventSource: null,
        eventType: null,
        taskText: "",
      },
    ],
  }),
  part({
    key: "rater",
    kind: "agent",
    title: "Preisprüfer",
    detail: "Preise",
    departmentId: "d2",
    departmentName: "Entwicklung",
  }),
  part({
    key: "mission",
    kind: "change",
    title: "Buchhalter",
    detail: "agent.mission.set",
    departmentName: "Buchhaltung",
  }),
  part({
    key: "flow",
    kind: "flow",
    title: "angebote",
    detail: "2 stages",
    dependsOn: ["writer"],
    stages: [
      {
        id: "draft",
        kind: "agent",
        title: "Angebot schreiben",
        target: "Angebotsschreiber",
        handoffType: null,
      },
      { id: "ok", kind: "approval", title: null, target: "Buchhaltung", handoffType: null },
    ],
  }),
];

const draft: SolutionDTO = {
  id: "p1",
  status: "draft",
  sessionId: "s1",
  summary: "Angebote aus Anfragen",
  rationale: "Ein Agent schreibt, Buchhaltung gibt frei.",
  expiresAt: null,
  parts,
  mayApply: true,
  created: null,
  skipped: [],
  unpublished: [],
  flowDraftId: null,
  refusal: null,
  failedPart: null,
  failedStep: null,
  failedReason: null,
  issues: [],
  notices: {},
};

beforeEach(() => {
  m.card = draft;
  m.error = false;
  m.apply.mockReset();
  m.applyError = null;
  m.applyPending = false;
});

describe("SolutionCard", () => {
  it("shows the rationale and every group of parts", () => {
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByText("Angebote aus Anfragen")).toBeInTheDocument();
    expect(screen.getByText("Ein Agent schreibt, Buchhaltung gibt frei.")).toBeInTheDocument();
    const departments = screen.getByRole("region", { name: "New departments" });
    expect(within(departments).getByText("Vertrieb")).toBeInTheDocument();
    const agents = screen.getByRole("region", { name: "New agents" });
    expect(within(agents).getByText("Angebotsschreiber")).toBeInTheDocument();
    expect(within(agents).getByText("New department: Vertrieb")).toBeInTheDocument();
    expect(within(agents).getByText("Entwicklung")).toBeInTheDocument();
    expect(within(agents).getByText("Mistral")).toBeInTheDocument();
    expect(within(agents).getByText("Angebote prüfen")).toBeInTheDocument();
    expect(within(agents).getByText("Every weekday at 7:00 (Europe/Berlin)")).toBeInTheDocument();
    const changes = screen.getByRole("region", { name: "Changes" });
    expect(within(changes).getByText("Buchhalter")).toBeInTheDocument();
    expect(within(changes).getByText("New mission")).toBeInTheDocument();
    const flow = screen.getByRole("region", { name: "Flow" });
    expect(within(flow).getByText("angebote")).toBeInTheDocument();
    expect(within(flow).getByText("2 stages")).toBeInTheDocument();
    const stages = within(flow).getByRole("list", { name: "Stages" });
    expect(within(stages).getByText("Angebot schreiben")).toBeInTheDocument();
    expect(within(stages).getByText(/Angebotsschreiber/)).toBeInTheDocument();
    expect(within(stages).getByText("ok")).toBeInTheDocument();
    expect(within(stages).getByText(/Approval/)).toBeInTheDocument();
  });

  it("applies every part by default", () => {
    render(<SolutionCard proposalId="p1" />);
    for (const name of ["Vertrieb", "Angebotsschreiber", "Preisprüfer", "Buchhalter", "angebote"]) {
      expect(screen.getByRole("checkbox", { name: `Include ${name}` })).toBeChecked();
    }
    fireEvent.click(screen.getByRole("button", { name: "Create selected" }));
    expect(m.apply).toHaveBeenCalledWith(["sales", "writer", "rater", "mission", "flow"]);
  });

  it("leaves out an unchecked part and says what then cannot go with it", () => {
    render(<SolutionCard proposalId="p1" />);
    fireEvent.click(screen.getByRole("checkbox", { name: "Include Angebotsschreiber" }));
    // The flow runs the agent left out: it would be skipped too.
    const flow = screen.getByRole("region", { name: "Flow" });
    expect(
      within(flow).getByText('Needs "Angebotsschreiber", which you left out'),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create selected" }));
    expect(m.apply).toHaveBeenCalledWith(["sales", "rater", "mission", "flow"]);
  });

  it("names what a part the person may not apply needs, and leaves it out", () => {
    m.card = {
      ...draft,
      parts: parts.map((p) =>
        p.key === "rater"
          ? { ...p, allowed: false, needs: "agent:manage" }
          : p.key === "flow"
            ? { ...p, allowed: false, needs: "flow:manage" }
            : p,
      ),
    };
    render(<SolutionCard proposalId="p1" />);
    expect(
      screen.getByText("Needs someone who may manage agents in Entwicklung"),
    ).toBeInTheDocument();
    expect(screen.getByText("Needs someone who may manage flows")).toBeInTheDocument();
    const rater = screen.getByRole("checkbox", { name: "Include Preisprüfer" });
    expect(rater).not.toBeChecked();
    expect(rater).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Create selected" }));
    expect(m.apply).toHaveBeenCalledWith(["sales", "writer", "mission"]);
  });

  it("names the department a flow needs managing in, and leaves the flow out", () => {
    // The verdict asks the flow's owning department (and, for a move, the
    // old one): a flow toggle elsewhere does not cover it.
    m.card = {
      ...draft,
      parts: parts.map((p) =>
        p.key === "flow"
          ? {
              ...p,
              allowed: false,
              needs: "flow:manage",
              departmentId: "d-einkauf",
              departmentName: "Einkauf",
            }
          : p,
      ),
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByText("Needs someone who may manage flows in Einkauf")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create selected" }));
    expect(m.apply).toHaveBeenCalledWith(["sales", "writer", "rater", "mission"]);
  });

  it("says when a part is blocked by one the person may not apply", () => {
    m.card = {
      ...draft,
      parts: parts.map((p) =>
        p.key === "sales"
          ? { ...p, allowed: false, needs: "department:manage" }
          : p.key === "writer"
            ? { ...p, allowed: false, blockedBy: ["sales"] }
            : p,
      ),
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByText("Needs someone who may manage departments")).toBeInTheDocument();
    expect(screen.getByText('Needs "Vertrieb", which will not be created')).toBeInTheDocument();
  });

  it("offers no create button when nothing may be applied", () => {
    m.card = { ...draft, mayApply: false, parts: parts.map((p) => ({ ...p, allowed: false })) };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.queryByRole("button", { name: "Create selected" })).not.toBeInTheDocument();
  });

  it("shows a change saved as a draft only", () => {
    m.card = {
      ...draft,
      parts: parts.map((p) => (p.key === "mission" ? { ...p, unpublished: true } : p)),
    };
    render(<SolutionCard proposalId="p1" />);
    expect(
      screen.getByText("Saved as a draft: needs someone who may publish it"),
    ).toBeInTheDocument();
  });

  it("shows what an edit of a flow changes, and warns when it went stale", () => {
    m.card = {
      ...draft,
      parts: parts.map((p) =>
        p.key === "flow"
          ? {
              ...p,
              editsFlow: true,
              flowId: "f1",
              stale: true,
              diff: { added: ["ok"], changed: ["draft"], removed: ["gone"] },
            }
          : p,
      ),
    };
    render(<SolutionCard proposalId="p1" />);
    const flow = screen.getByRole("region", { name: "Flow" });
    const diff = within(flow).getByRole("list", { name: "What changes" });
    expect(within(diff).getByText("Added stages: ok")).toBeInTheDocument();
    expect(within(diff).getByText("Changed stages: draft")).toBeInTheDocument();
    expect(within(diff).getByText("Removed stages: gone")).toBeInTheDocument();
    expect(
      within(flow).getByText(
        "Someone published a newer version of this flow since. Check the draft in the editor before you publish it.",
      ),
    ).toBeInTheDocument();
  });

  it("after apply links the created agents and opens the new flow in the editor", () => {
    m.card = {
      ...draft,
      status: "applied",
      mayApply: false,
      created: { departments: { sales: "d9" }, agents: { writer: "a1" }, changes: ["mission"] },
      skipped: [
        {
          part: "rater",
          kind: "agent",
          needs: "agent:manage",
          departmentId: "d2",
          departmentName: "Entwicklung",
          blockedBy: [],
          message: null,
        },
      ],
      unpublished: [{ part: "mission", needs: "agent_version:publish", message: "" }],
      flowDraftId: "p1",
      notices: { flow: ["flow_agent_awaiting_hire"] },
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("status")).toHaveTextContent("Created");
    expect(screen.getByRole("link", { name: "Angebotsschreiber" })).toHaveAttribute(
      "href",
      "/agents/a1",
    );
    expect(
      screen.getByText("Skipped Preisprüfer: needs someone who may manage agents in Entwicklung"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Buchhalter: saved as a draft, needs someone who may publish it"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "A new agent of the flow still waits for its hiring approval; publish the flow once it is approved.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open flow in editor" })).toHaveAttribute(
      "href",
      "/flows/new?draft=p1",
    );
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create selected" })).not.toBeInTheDocument();
  });

  it("opens an edited flow's draft in that flow's editor", () => {
    m.card = {
      ...draft,
      status: "applied",
      parts: parts.map((p) => (p.key === "flow" ? { ...p, editsFlow: true, flowId: "f1" } : p)),
      created: { departments: {}, agents: {}, changes: [] },
      flowDraftId: "p1",
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("link", { name: "Open flow in editor" })).toHaveAttribute(
      "href",
      "/flows/f1/edit?draft=p1",
    );
  });

  it("lists what a change does, and all that a new agent gets", () => {
    const changes = (value: string) => [{ lines: [{ field: "mission", value }] }];
    m.card = {
      ...draft,
      parts: parts.map((p) =>
        p.kind === "change" || p.kind === "agent" ? { ...p, changes: changes(`Tu ${p.key}`) } : p,
      ),
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByText("Tu mission")).toBeVisible();
    expect(screen.getByText("Tu writer")).toBeInTheDocument();
    expect(screen.getAllByText("Everything it gets (1 entries)")).toHaveLength(2);
  });

  it("names the part a refused apply failed on", () => {
    m.card = {
      ...draft,
      refusal: "step_failed",
      failedPart: "writer",
      failedReason: "trigger_invalid",
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "“Angebotsschreiber” could not be created: The schedule or event is not valid. Nothing was created.",
    );
  });

  it.each(["system_not_shown", "system_login_held", "system_limits_held"])(
    "sends the person to the agent's settings (%s)",
    (refusal) => {
      m.card = { ...draft, refusal, failedPart: "mission" };
      render(<SolutionCard proposalId="p1" />);
      expect(screen.getByRole("alert")).toHaveTextContent(/agent's settings/);
    },
  );

  it("names the flow's stages when the flow would not pass publishing", () => {
    m.card = {
      ...draft,
      refusal: "flow_invalid",
      failedPart: "flow",
      issues: [{ code: "x", message: "m", part: "flow", step: null, stageId: "ok" }],
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "“angebote” could not be created: the flow would not pass publishing (stage ok). Nothing was created.",
    );
  });

  it("says when the solution was already applied elsewhere", () => {
    m.applyError = new ApiError(
      JSON.stringify({ error: "solution:already_applied", issues: [] }),
      409,
      { detail: { error: "solution:already_applied", issues: [] } },
    );
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent("This solution was already applied.");
  });

  it("collapses to a line once replaced", () => {
    m.card = { ...draft, status: "superseded" };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByText("Replaced by a newer proposal")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("shows only that its system is blocked while it is", () => {
    m.card = { ...draft, parts: [], summary: "", mayApply: false, hiddenBecause: "blocked" };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("status")).toHaveTextContent("Proposal");
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(/blocked/);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  });

  it("says why when an apply meets a block", () => {
    m.card = draft;
    m.applyError = new ApiError("Conflict", 409, {
      detail: { error: "solution:system_blocked", issues: [] },
    });
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent(/administrators have blocked/);
  });

  it("offers to propose an expired solution again", () => {
    const propose = vi.fn();
    m.card = { ...draft, status: "expired", mayApply: false };
    render(<SolutionCard proposalId="p1" onPropose={propose} />);
    expect(screen.getByRole("status")).toHaveTextContent("Expired");
    expect(screen.queryByRole("button", { name: "Create selected" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Propose again" }));
    expect(propose).toHaveBeenCalledWith("/agent Please propose Angebote aus Anfragen again.");
  });

  it("is read-only where it may not act", () => {
    render(<SolutionCard proposalId="p1" readOnly />);
    expect(screen.queryByRole("button", { name: "Create selected" })).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Include Vertrieb" })).toBeDisabled();
  });

  it("says so when the card cannot be read", () => {
    m.card = undefined;
    m.error = true;
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByText("Preview unavailable")).toBeInTheDocument();
  });
  it("warns before apply what a new agent will still need", () => {
    m.card = {
      ...draft,
      parts: parts.map((p) =>
        p.key === "writer" ? { ...p, warnings: ["hire_approval", "trigger_needs_login"] } : p,
      ),
    };
    render(<SolutionCard proposalId="p1" />);
    const agents = screen.getByRole("region", { name: "New agents" });
    expect(
      within(agents).getByText("Will wait for hiring approval before it can work."),
    ).toBeInTheDocument();
    expect(within(agents).getByText(/Its email trigger needs a login first/)).toBeInTheDocument();
  });

  it("names a department the reader may not see only as another one", () => {
    m.card = {
      ...draft,
      parts: parts.map((p) =>
        p.key === "flow"
          ? {
              ...p,
              stages: [
                {
                  id: "send",
                  kind: "handoff",
                  title: null,
                  target: "other_department",
                  handoffType: "deal.won",
                },
              ],
            }
          : p,
      ),
    };
    render(<SolutionCard proposalId="p1" />);
    const stages = screen.getByRole("list", { name: "Stages" });
    expect(within(stages).getByText(/deal\.won → another department/)).toBeInTheDocument();
  });

  it("disables the button while the apply runs", () => {
    m.applyPending = true;
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("button", { name: "Create selected" })).toBeDisabled();
  });

  it("shows the applied view once a 409 is read back", () => {
    // Applied in another tab: the 409 refetches the card, which is applied.
    m.applyError = new ApiError("conflict", 409, {
      detail: { error: "solution:already_applied", issues: [] },
    });
    m.card = {
      ...draft,
      status: "applied",
      mayApply: false,
      created: { departments: {}, agents: { writer: "a1" }, changes: [] },
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("link", { name: "Angebotsschreiber" })).toHaveAttribute(
      "href",
      "/agents/a1",
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Create selected" })).toBeNull();
  });

  it("prefers this tab's own refusal over a stored one", () => {
    m.card = { ...draft, refusal: "nothing_to_apply" };
    m.applyError = new ApiError("conflict", 409, {
      detail: { error: "solution:expired", issues: [] },
    });
    render(<SolutionCard proposalId="p1" />);
    expect(screen.getByRole("alert")).toHaveTextContent("This proposal has expired.");
  });

  it("offers no editor for an edit the reader may not see", () => {
    m.card = {
      ...draft,
      status: "applied",
      parts: parts.map((p) => (p.key === "flow" ? { ...p, editsFlow: true, flowId: null } : p)),
      created: { departments: {}, agents: {}, changes: [] },
      flowDraftId: "p1",
    };
    render(<SolutionCard proposalId="p1" />);
    expect(screen.queryByRole("link", { name: "Open flow in editor" })).toBeNull();
  });
});

describe("SolutionCard flow triggers", () => {
  const proposed = [
    flowTrigger({
      index: 0,
      kind: "cron",
      name: "Morgens",
      cronExpression: "0 7 * * 1-5",
      timezone: "Europe/Berlin",
    }),
    flowTrigger({
      index: 1,
      kind: "event",
      eventSource: "core",
      eventType: "agent_run.finished",
      source: "Angebotsschreiber",
    }),
    flowTrigger({
      index: 2,
      kind: "event",
      eventSource: "mail",
      eventType: "mail.received",
      listener: "Sortierer",
    }),
    flowTrigger({ index: 3, kind: "cron", refusal: "invalid cron expression: nie" }),
    flowTrigger({ index: 4, kind: "webhook", needs: "trigger:manage" }),
  ];

  it("lists what starts the flow, created switched off, and what cannot be created", () => {
    m.card = { ...draft, parts: withTriggers(proposed) };
    render(<SolutionCard proposalId="p1" />);
    const flow = screen.getByRole("region", { name: "Flow" });
    const list = within(flow).getByRole("list", { name: "Starts" });
    expect(
      within(list).getByText("Morgens: Every weekday at 7:00 (Europe/Berlin)"),
    ).toBeInTheDocument();
    expect(within(list).getByText("When Angebotsschreiber finishes a run")).toBeInTheDocument();
    expect(
      within(list).getByText("When mail reports mail.received (listens: Sortierer)"),
    ).toBeInTheDocument();
    expect(
      within(list).getByText("Cannot be created: invalid cron expression: nie"),
    ).toBeInTheDocument();
    expect(
      within(list).getByText("Not created: needs someone who may manage triggers"),
    ).toBeInTheDocument();
    expect(
      within(flow).getByText(
        "Will be created switched off; switch them on in the editor after publishing.",
      ),
    ).toBeInTheDocument();
  });

  it("says after apply which triggers exist and which wait for the first publish", () => {
    m.card = {
      ...draft,
      status: "applied",
      mayApply: false,
      created: { departments: {}, agents: {}, changes: [] },
      flowDraftId: "p1",
      parts: withTriggers([
        { ...proposed[0], status: "created" },
        { ...proposed[1], status: "on_publish" },
        { ...proposed[3], status: "refused", reason: "invalid cron expression: nie" },
      ]),
    };
    render(<SolutionCard proposalId="p1" />);
    const list = screen.getByRole("list", { name: "Starts" });
    expect(within(list).getByText("Created, switched off")).toBeInTheDocument();
    expect(
      within(list).getByText("Created switched off when you publish the flow"),
    ).toBeInTheDocument();
    expect(within(list).getByText("Not created: invalid cron expression: nie")).toBeInTheDocument();
  });
});

describe("solutionNeedsText in German", () => {
  it("puts the department before the verb", () => {
    const de = (_en: string, de: string) => de;
    expect(solutionNeedsText("agent:manage", "Vertrieb", de)).toBe(
      "jemanden, der in Vertrieb Agenten verwalten darf",
    );
    expect(solutionNeedsText("flow:manage", null, de)).toBe("jemanden, der Flows verwalten darf");
    expect(solutionNeedsText("flow:manage", "Einkauf", de)).toBe(
      "jemanden, der in Einkauf Flows verwalten darf",
    );
  });
});
