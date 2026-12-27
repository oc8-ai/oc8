// Own words in somebody else's run take that person's account away from it: one
// line beside the field says so, before anything is sent.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => () => false,
  useMayManageAgent: () => () => false,
}));

import { ApprovalPane, ApprovalsWidget } from "@/components/dashboard/widgets/approvals-widget";
import * as hooks from "@/lib/hooks";
import type { Approval, Clarification } from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";

const ANSWER =
  "Antwortest du in eigenen Worten, läuft der Lauf ohne das Konto der Person weiter, für die er arbeitet.";
const COMMENT =
  "Schreibst du hier etwas, geht es ohne das Konto der Person weiter, für die gearbeitet wird.";
const REJECTION =
  "Lehnst du ab, geht es ohne das Konto der Person weiter, für die gearbeitet wird.";

const show = (ui: React.ReactElement) =>
  render(
    <LanguageProvider>
      <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
    </LanguageProvider>,
  );

beforeEach(() => window.localStorage.setItem("oc8-lang", "de"));
afterEach(() => {
  window.localStorage.removeItem("oc8-lang");
  vi.restoreAllMocks();
});

function open(over: Partial<Clarification>) {
  const question = {
    id: "c1",
    runId: "r1",
    agentId: "a",
    agentName: "Nora",
    departmentId: "d",
    departmentName: "Vertrieb",
    question: "Welche Region?",
    status: "open",
    mayAnswer: true,
    createdAt: new Date().toISOString(),
    ...over,
  };
  vi.spyOn(hooks, "useApprovals").mockReturnValue({ data: [], isPending: false } as never);
  vi.spyOn(hooks, "useClarifications").mockReturnValue({
    data: [question],
    isPending: false,
  } as never);
  vi.spyOn(hooks, "useStanding").mockReturnValue({
    seats: [],
    decidesEverywhere: true,
    unrestricted: true,
    unassigned: false,
    pending: false,
  } as never);
  vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
  vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);
  show(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />);
  fireEvent.click(screen.getAllByText("Welche Region?")[0]);
}

const PICK = {
  id: "region",
  prompt: "Region",
  kind: "single" as const,
  allowOther: true,
  required: true,
  options: [{ key: "eu", label: "EU", detail: "" }],
};

describe("a free-text answer in the inbox", () => {
  it("says what it does to somebody else's run", () => {
    open({ wordsEndAccount: true });
    expect(screen.getByText(ANSWER)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveAccessibleDescription(ANSWER);
  });

  it("says nothing where it changes nothing", () => {
    open({ wordsEndAccount: false });
    expect(screen.getByRole("textbox")).toBeInTheDocument();
    expect(screen.queryByText(ANSWER)).toBeNull();
  });

  it("says it with an own answer only: an offered option ends nothing", () => {
    open({ wordsEndAccount: true, questions: [PICK] });
    fireEvent.click(screen.getByRole("button", { name: "EU" }));
    expect(screen.queryByText(ANSWER)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Andere Antwort" }));
    expect(screen.getByText(ANSWER)).toBeInTheDocument();
  });
});

describe("a comment on an approval", () => {
  const card = (over: Partial<Approval>, mayAct = true) =>
    show(
      <ApprovalPane
        approval={{
          id: "p1",
          agentId: "a",
          agentName: "Nora",
          title: "Mail senden",
          detail: "",
          amount: null,
          time: "",
          status: "pending",
          ...over,
        }}
        mayAct={mayAct}
        viewOnlyBecause="seat"
        busy={false}
        onDecide={vi.fn()}
      />,
    );

  it("says that any comment has that effect", () => {
    card({ commentEndsAccount: "any" });
    expect(screen.getByRole("textbox")).toHaveAccessibleDescription(COMMENT);
  });

  it("says that only a rejection has it", () => {
    card({ commentEndsAccount: "reject" });
    expect(screen.getByRole("textbox")).toHaveAccessibleDescription(REJECTION);
  });

  it("says nothing where it has none, or to somebody who cannot decide", () => {
    card({ commentEndsAccount: null });
    card({ commentEndsAccount: "any" }, false);
    expect(screen.queryByText(COMMENT)).toBeNull();
    expect(screen.queryByText(REJECTION)).toBeNull();
  });
});
