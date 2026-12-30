// An approval whose words are not for the reader (`contentHidden`, R97): My
// work, the dashboard and the agent's Live tab say that one is waiting and who
// asks, that its content is withheld, and offer nothing that would be refused.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => () => true,
  useMayManageAgent: () => () => false,
}));
vi.mock("@/lib/api", () => ({
  api: { get: vi.fn() },
  ApiError: class extends Error {},
}));
vi.mock("@/components/my-work-sheet", () => ({ MyWorkSheet: () => null }));

import { DecisionCard } from "@/components/conversation/decision-card";
import { HeldCallCard } from "@/components/conversation/held-call-card";
import { LiveWaiting } from "@/components/conversation/live-waiting";
import {
  ApprovalsWidget,
  ApprovalsWidgetBody,
} from "@/components/dashboard/widgets/approvals-widget";
import { NeedsMeWidget } from "@/components/dashboard/widgets/needs-me-widget";
import * as hooks from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";

const DE = "Dieser Inhalt ist für dich nicht freigegeben.";
const EN = "This content isn't shared with you.";

const HIDDEN: hooks.Approval = {
  id: "a1",
  agentId: "a",
  agentName: "Nora",
  departmentId: "d",
  departmentName: "Vertrieb",
  title: "",
  detail: "",
  amount: null,
  time: "",
  status: "pending",
  actionType: "decision",
  options: [],
  runId: null,
  createdAt: new Date().toISOString(),
  contentHidden: true,
};

const show = (ui: React.ReactElement) =>
  render(
    <LanguageProvider>
      <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
    </LanguageProvider>,
  );

let decidesEverywhere = false;

beforeEach(() => {
  decidesEverywhere = false;
  window.localStorage.setItem("oc8-lang", "de");
  const query = (data: unknown) => ({ data, isPending: false }) as never;
  vi.spyOn(hooks, "useApprovals").mockReturnValue(query([HIDDEN]));
  vi.spyOn(hooks, "useRuns").mockReturnValue(query([]));
  vi.spyOn(hooks, "useClarifications").mockReturnValue(query([]));
  vi.spyOn(hooks, "useStanding").mockImplementation(
    () =>
      ({
        seats: [],
        decidesEverywhere,
        unrestricted: decidesEverywhere,
        unassigned: false,
        pending: false,
      }) as never,
  );
  vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
  vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);
});
afterEach(() => {
  window.localStorage.removeItem("oc8-lang");
  vi.restoreAllMocks();
});

function expectNothingToDecide(pane: HTMLElement) {
  expect(within(pane).queryByRole("textbox")).toBeNull();
  for (const name of [/Zustimmen|Approve/, /Ablehnen|Reject/, /Oscar/]) {
    expect(within(pane).queryByRole("button", { name })).toBeNull();
  }
  expect(within(pane).queryByText(/kannst diesen Vorgang einsehen/)).toBeNull();
}

describe("a withheld approval", () => {
  it.each([
    ["de", DE, "Wartet auf eine Freigabe."],
    ["en", EN, "Waiting for an approver."],
  ])("is listed and opened with the one sentence (%s)", (lang, sentence, who) => {
    window.localStorage.setItem("oc8-lang", lang);
    show(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: new RegExp(sentence) }));
    const dialog = screen.getByRole("dialog", { name: sentence });
    expect(within(dialog).getByTestId("content-withheld")).toHaveTextContent(sentence);
    expect(within(dialog).getByText("Nora")).toBeInTheDocument();
    expect(within(dialog).getByText("Vertrieb")).toBeInTheDocument();
    expect(within(dialog).getByText(who)).toBeInTheDocument();
    expectNothingToDecide(dialog);
  });

  it("opens the same way on the approvals page and in the side panel", () => {
    show(
      <ApprovalsWidgetBody config={{}} onConfigChange={vi.fn()} initialSelectedId="a1" inline />,
    );
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(DE);
    expect(screen.queryByRole("heading")).toBeNull();
    expectNothingToDecide(document.body);
  });

  it("offers no decision even where the seat would allow one", () => {
    decidesEverywhere = true;
    show(
      <ApprovalsWidgetBody config={{}} onConfigChange={vi.fn()} initialSelectedId="a1" inline />,
    );
    expectNothingToDecide(document.body);
  });

  it("stands in the dashboard's list without a link to decide it", () => {
    show(<NeedsMeWidget config={{}} onConfigChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: DE }));
    expect(screen.queryByText("Entscheiden")).toBeNull();
  });

  it("stands in the agent's Live tab without a button to review it", () => {
    show(<LiveWaiting agentId="a" chatRunIds={new Set()} />);
    expect(screen.getByText(DE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Prüfen" })).toBeNull();
  });

  it("shows no empty question and no options in a chat", () => {
    show(<DecisionCard approval={HIDDEN} mayDecide />);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(DE);
    expect(screen.queryByRole("heading")).toBeNull();
    expect(screen.queryByText(/kannst diese Entscheidung lesen/)).toBeNull();
  });

  it("shows no buttons for a held call in a chat", () => {
    decidesEverywhere = true;
    show(<HeldCallCard approval={{ ...HIDDEN, actionType: "tool_send" }} />);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(DE);
    expect(screen.queryByRole("button")).toBeNull();
  });
});

// Who decides it, though a part of it is told to one person alone.
describe("an approval with a part that is for somebody else alone", () => {
  const PART_DE =
    "Ein Teil davon ist nur für eine andere Person bestimmt und wird hier nicht gezeigt.";
  const PART_EN = "Part of this is meant for another person alone and is not shown here.";
  const OUTWARD = "Dabei geht etwas nach außen, und das lässt sich nicht zurücknehmen.";
  const PART: hooks.Approval = { ...HIDDEN, actionType: "tool_send", partWithheld: true };
  const pane = () =>
    show(
      <ApprovalsWidgetBody config={{}} onConfigChange={vi.fn()} initialSelectedId="a1" inline />,
    );
  let decide: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    decidesEverywhere = true;
    decide = vi.fn().mockResolvedValue({ resumed: true });
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [PART], isPending: false } as never);
    vi.spyOn(hooks, "useDecideApproval").mockReturnValue({
      isPending: false,
      mutateAsync: decide,
      mutate: decide,
    } as never);
  });

  it.each([
    ["de", PART_DE],
    ["en", PART_EN],
  ])("says so before it is decided (%s)", (lang, sentence) => {
    window.localStorage.setItem("oc8-lang", lang);
    pane();
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(sentence);
    expect(screen.queryByText(/Wartet auf eine Freigabe|Waiting for an approver/)).toBeNull();
  });

  it("is approved only on a second yes that says it again", async () => {
    pane();
    fireEvent.click(screen.getByRole("button", { name: "Zustimmen" }));
    expect(decide).not.toHaveBeenCalled();
    const asked = await screen.findByRole("alertdialog");
    expect(asked).toHaveTextContent(PART_DE);
    expect(asked).toHaveTextContent(OUTWARD);
    fireEvent.click(within(asked).getByRole("button", { name: "Ja, zustimmen" }));
    expect(decide).toHaveBeenCalledWith(
      expect.objectContaining({ approvalId: "a1", decision: "approve" }),
    );
  });

  it("is rejected with a reason", () => {
    pane();
    const reject = screen.getByRole("button", { name: "Ablehnen" });
    expect(reject).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Frag Anna" } });
    fireEvent.click(reject);
    expect(decide).toHaveBeenCalledWith(
      expect.objectContaining({ approvalId: "a1", decision: "reject", reason: "Frag Anna" }),
    );
  });

  it("offers no yes to a choice nobody showed", () => {
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [{ ...PART, actionType: "decision" }],
      isPending: false,
    } as never);
    pane();
    expect(screen.queryByRole("button", { name: "Zustimmen" })).toBeNull();
    expect(screen.getByRole("button", { name: "Ablehnen" })).toBeInTheDocument();
    expect(screen.getByText(/Zur Auswahl steht etwas, das du nicht siehst/)).toBeInTheDocument();
  });

  it("can only be rejected while a system it comes from is blocked, and says why", () => {
    const BLOCKED: hooks.Approval = {
      ...PART,
      actionType: "copilot.agent_builder",
      hiddenBecause: "blocked",
    };
    vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [BLOCKED], isPending: false } as never);
    pane();
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(
      /Administration gerade für persönliche Zugänge gesperrt/,
    );
    expect(screen.queryByText(PART_DE)).toBeNull();
    expect(screen.queryByRole("button", { name: "Zustimmen" })).toBeNull();
    expect(screen.getByRole("button", { name: "Ablehnen" })).toBeInTheDocument();
    expect(screen.getByText("Bis dahin kannst du nur ablehnen und sagen, warum.")).toBeVisible();
  });

  it("can be rejected on the page by its own person, who has no seat", () => {
    decidesEverywhere = false;
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      data: [{ ...PART, hiddenBecause: "blocked" }],
      isPending: false,
    } as never);
    pane();
    expect(screen.getByRole("button", { name: "Ablehnen" })).toBeInTheDocument();
  });

  it("leads to the decision from the dashboard and the Live tab", () => {
    show(<NeedsMeWidget config={{}} onConfigChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: PART_DE }));
    expect(screen.getByText("Entscheiden")).toBeInTheDocument();
    show(<LiveWaiting agentId="a" chatRunIds={new Set()} />);
    expect(screen.getByRole("button", { name: "Prüfen" })).toBeInTheDocument();
  });

  it("is allowed in a chat on the same second yes", async () => {
    show(<HeldCallCard approval={PART} />);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(PART_DE);
    expect(screen.getByRole("button", { name: "Ablehnen" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Erlauben" }));
    expect(decide).not.toHaveBeenCalled();
    const asked = await screen.findByRole("alertdialog");
    expect(asked).toHaveTextContent(PART_DE);
    expect(asked).toHaveTextContent(OUTWARD);
    fireEvent.click(within(asked).getByRole("button", { name: "Ja, zustimmen" }));
    expect(decide.mock.calls[0][0]).toMatchObject({ approvalId: "a1", decision: "approve" });
  });

  it.each([true, false])(
    "can only be rejected in a chat while its system is blocked (decides everywhere: %s)",
    (everywhere) => {
      // Without a seat: a person's own card is decided by them alone, as the server says.
      decidesEverywhere = everywhere;
      const blocked: hooks.Approval = { ...PART, hiddenBecause: "blocked" };
      show(<HeldCallCard approval={blocked} />);
      expect(screen.getByTestId("content-withheld")).toHaveTextContent(/gerade.*gesperrt/);
      expect(screen.queryByRole("button", { name: "Erlauben" })).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Ablehnen" }));
      expect(decide.mock.calls[0][0]).toMatchObject({ approvalId: "a1", decision: "reject" });
    },
  );

  it("says on a choice in a chat that its system is blocked", () => {
    const blocked: hooks.Approval = { ...PART, actionType: "decision", hiddenBecause: "blocked" };
    show(<DecisionCard approval={blocked} mayDecide />);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(/gerade.*gesperrt/);
  });

  it("is a choice in a chat that can only be rejected, with a reason", () => {
    show(<DecisionCard approval={{ ...PART, actionType: "decision" }} mayDecide />);
    expect(screen.getByTestId("content-withheld")).toHaveTextContent(PART_DE);
    expect(screen.queryByText("Wartet auf eine Freigabe.")).toBeNull();
    const reject = screen.getByRole("button", { name: "Ablehnen" });
    expect(reject).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Frag Anna" } });
    fireEvent.click(reject);
    expect(decide.mock.calls[0][0]).toEqual({
      approvalId: "a1",
      decision: "reject",
      reason: "Frag Anna",
    });
  });

  it("is no choice in a chat for who does not decide", () => {
    show(<DecisionCard approval={{ ...PART, actionType: "decision" }} mayDecide={false} />);
    expect(screen.getByText("Wartet auf eine Freigabe.")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
