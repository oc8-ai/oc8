// A question its reader may neither answer nor see (R94): My work and the
// agent's Live tab say that one is open, that its words are withheld, and
// offer nothing that would be refused.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => () => true,
  useMayManageAgent: () => () => false,
}));
vi.mock("@/lib/api", () => ({ api: { get: vi.fn() } }));
vi.mock("@/components/my-work-sheet", () => ({ MyWorkSheet: () => null }));

import { LiveWaiting } from "@/components/conversation/live-waiting";
import { ApprovalsWidget } from "@/components/dashboard/widgets/approvals-widget";
import { NeedsMeWidget } from "@/components/dashboard/widgets/needs-me-widget";
import * as hooks from "@/lib/hooks";
import { LanguageProvider } from "@/lib/i18n";

const WITHHELD = "Dieser Inhalt ist für dich nicht freigegeben.";
const WHO_ANSWERS = "Die Frage beantwortet, wer in dieser Abteilung entscheiden darf.";

const show = (ui: React.ReactElement) =>
  render(
    <LanguageProvider>
      <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
    </LanguageProvider>,
  );

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  const query = (data: unknown) => ({ data, isPending: false }) as never;
  vi.spyOn(hooks, "useApprovals").mockReturnValue(query([]));
  vi.spyOn(hooks, "useRuns").mockReturnValue(query([]));
  vi.spyOn(hooks, "useRun").mockReturnValue(query(undefined));
  vi.spyOn(hooks, "useClarifications").mockReturnValue(
    query([
      {
        id: "c1",
        runId: "r1",
        agentId: "a",
        agentName: "Nora",
        departmentId: "d",
        departmentName: "Vertrieb",
        question: "",
        questions: [],
        contextLabel: null,
        contentHidden: true,
        status: "open",
        createdAt: new Date().toISOString(),
      },
    ]),
  );
  vi.spyOn(hooks, "useStanding").mockReturnValue({
    seats: [],
    decidesEverywhere: false,
    unrestricted: false,
    unassigned: false,
    pending: false,
  } as never);
  vi.spyOn(hooks, "useDecideApproval").mockReturnValue({ isPending: false } as never);
  vi.spyOn(hooks, "useAnswerClarification").mockReturnValue({ isPending: false } as never);
});
afterEach(() => {
  window.localStorage.removeItem("oc8-lang");
  vi.restoreAllMocks();
});

describe("a withheld question", () => {
  it("is listed and opened in My work with the one sentence and who answers it", () => {
    show(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: new RegExp(WITHHELD) }));
    const dialog = screen.getByRole("dialog", { name: WITHHELD });
    expect(within(dialog).getByTestId("content-withheld")).toHaveTextContent(WITHHELD);
    expect(within(dialog).getByText("Nora")).toBeInTheDocument();
    expect(within(dialog).getByText(WHO_ANSWERS)).toBeInTheDocument();
    // Neither "waiting on your answer" nor "you can read this question".
    expect(within(dialog).queryByText(/deine Antwort|kannst diese Frage lesen/)).toBeNull();
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Antworten" })).toBeNull();
  });

  it("stands in the dashboard's list without a link to answer it", () => {
    show(<NeedsMeWidget config={{}} onConfigChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: WITHHELD }));
    expect(screen.queryByText("Beantworten")).toBeNull();
  });

  it("stands in the agent's Live tab without a button to answer it", () => {
    show(<LiveWaiting agentId="a" chatRunIds={new Set()} />);
    expect(screen.getByText(WITHHELD)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Antworten" })).toBeNull();
  });
});
