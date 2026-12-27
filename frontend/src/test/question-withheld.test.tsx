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

const query = (data: unknown) => ({ data, isPending: false }) as never;

const questions = (over: object = {}) =>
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
        mayAnswer: false,
        status: "open",
        createdAt: new Date().toISOString(),
        ...over,
      },
    ]),
  );

const standing = (over: object = {}) =>
  vi.spyOn(hooks, "useStanding").mockReturnValue({
    seats: [],
    decidesEverywhere: false,
    unrestricted: false,
    unassigned: false,
    pending: false,
    ...over,
  } as never);

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  vi.spyOn(hooks, "useApprovals").mockReturnValue(query([]));
  vi.spyOn(hooks, "useRuns").mockReturnValue(query([]));
  vi.spyOn(hooks, "useRun").mockReturnValue(query(undefined));
  questions();
  standing();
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

  it("tells who answers for the department that it waits for somebody else", () => {
    standing({ decidesEverywhere: true, unrestricted: true });
    show(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: new RegExp(WITHHELD) }));
    const dialog = screen.getByRole("dialog", { name: WITHHELD });
    expect(within(dialog).getByText("Die Frage wartet auf jemand anderen.")).toBeInTheDocument();
    expect(within(dialog).queryByText(WHO_ANSWERS)).toBeNull();
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Antworten" })).toBeNull();
  });

  it("is answered by the one it is asked of, who sits in no department", () => {
    standing({ unassigned: true });
    questions({ question: "Soll ich zusagen?", contentHidden: false, mayAnswer: true });
    vi.spyOn(hooks, "useApprovals").mockReturnValue({
      error: new Error("403"),
      isPending: false,
    } as never);
    show(<ApprovalsWidget config={{}} onConfigChange={vi.fn()} />);
    expect(screen.queryByText("403")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Soll ich zusagen/ }));
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Ja" } });
    expect(within(dialog).getByRole("button", { name: "Antworten" })).toBeEnabled();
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
