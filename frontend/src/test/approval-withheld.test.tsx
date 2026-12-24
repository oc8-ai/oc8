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
