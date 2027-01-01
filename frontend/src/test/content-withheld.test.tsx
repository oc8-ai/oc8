// Content the reader may not see: one sentence in its place, never an empty
// bubble, and nothing to do with an answer that is not there.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  api: {
    get: (url: string) => getMock(url),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));
vi.mock("@tanstack/react-router", async (orig) => ({
  ...(await orig<typeof import("@tanstack/react-router")>()),
  Link: ({ children }: { children?: ReactNode }) => <a href="#x">{children}</a>,
  useNavigate: () => vi.fn(),
}));
vi.mock("@/lib/governance-hooks", async (orig) => ({
  ...(await orig<typeof import("@/lib/governance-hooks")>()),
  useCallerCapabilities: () => null,
  useCan: () => () => true,
  useMay: () => () => false,
  useMayManageAgent: () => () => false,
  useGovernance: () => ({ data: undefined }),
}));

import { AgentBatchDetail } from "@/components/agent-batch-detail";
import { Conversation } from "@/components/conversation";
import { AssistantTurn } from "@/components/conversation/assistant-turn";
import { UserTurn } from "@/components/conversation/user-turn";
import { ActivityWidget } from "@/components/dashboard/widgets/activity-widget";
import { RunStepTimeline } from "@/components/run-step-timeline";
import type { ChatMessageDTO, RunActivityDTO } from "@/lib/hooks-chat";
import { LanguageProvider } from "@/lib/i18n";
import { ActivityPage } from "@/routes/activity";
import { AgentRunHistory, LiveLog } from "@/routes/agents.$id";
import { Route as HandoffsRoute } from "@/routes/handoffs";

const LINE = "Dieser Inhalt ist für dich nicht freigegeben.";
const NO_ANSWER = /hat keine Antwort geliefert/;

function message(over: Partial<ChatMessageDTO> = {}): ChatMessageDTO {
  return {
    id: "a1",
    sessionId: "s",
    role: "assistant",
    content: "",
    runId: "r1",
    renderedComponents: [],
    createdAt: "2026-12-20T09:00:00Z",
    attachments: [],
    mode: null,
    contextRefs: [],
    authorMemberId: null,
    authorName: null,
    replyToId: "u1",
    contentHidden: true,
    ...over,
  };
}

const hiddenRun = (over: Record<string, unknown> = {}) => ({
  id: "r1",
  agentId: "a",
  state: "done",
  phase: null,
  output: null,
  failureReason: null,
  question: null,
  steps: 3,
  toolCalls: [],
  stepTimings: [{ step: 1, stepWallMs: 1200 }],
  taskId: null,
  renderedComponents: [],
  updatedAt: "2026-12-20T09:00:00Z",
  contentHidden: true,
  mayAnswer: false,
  stopVia: null,
  ...over,
});

let answers: Record<string, unknown> = {};

function show(ui: ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <LanguageProvider>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </LanguageProvider>,
  );
}

beforeEach(() => {
  window.localStorage.setItem("oc8-lang", "de");
  answers = {};
  getMock.mockReset();
  getMock.mockImplementation((url: string) =>
    url in answers
      ? Promise.resolve(answers[url])
      : Promise.reject(new Error(`not served: ${url}`)),
  );
});
afterEach(() => window.localStorage.removeItem("oc8-lang"));

describe("a withheld answer in a chat", () => {
  function turn(over: Partial<ChatMessageDTO> = {}, onRegenerate = vi.fn()) {
    show(
      <AssistantTurn
        sessionId="s"
        turn={{
          kind: "assistant",
          key: "k",
          replyToId: "u1",
          variants: [message(over)],
          liveRunId: null,
        }}
        run={hiddenRun() as unknown as RunActivityDTO}
        onRegenerate={onRegenerate}
      />,
    );
    return onRegenerate;
  }

  it("says so instead of an empty bubble, and not that no answer came", () => {
    turn();
    expect(screen.getByText(LINE)).toBeInTheDocument();
    expect(screen.queryByText(NO_ANSWER)).toBeNull();
  });

  it("says that a block hides it, where the server says so", () => {
    turn({ hiddenBecause: "blocked" });
    expect(screen.getByText(/stammt aus einem System, das.*gesperrt/)).toBeInTheDocument();
    expect(screen.queryByText(LINE)).toBeNull();
    expect(screen.queryByRole("button", { name: /kopieren/i })).toBeNull();
  });

  it("offers no copy, read-aloud or rating", () => {
    turn();
    for (const name of [/kopieren/i, /vorlesen/i, /Gute Antwort/, /Schlechte Antwort/]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
  });

  it("can still be asked again", () => {
    const onRegenerate = turn();
    fireEvent.click(screen.getByRole("button", { name: "Antwort neu erzeugen" }));
    expect(onRegenerate).toHaveBeenCalledWith("u1");
  });

  it("leaves an answer that is shown as it was", () => {
    turn({ content: "Drei Rechnungen sind offen.", contentHidden: false });
    expect(screen.getByText("Drei Rechnungen sind offen.")).toBeInTheDocument();
    expect(screen.queryByText(LINE)).toBeNull();
    expect(screen.getByRole("button", { name: "Antwort kopieren" })).toBeInTheDocument();
  });

  it("speaks English too", () => {
    window.localStorage.setItem("oc8-lang", "en");
    turn();
    expect(screen.getByText("This content isn't shared with you.")).toBeInTheDocument();
  });

  it("says the same of a run without a message, on the Live tab", () => {
    show(
      <AssistantTurn
        sessionId={null}
        turn={{
          kind: "assistant",
          key: "k",
          replyToId: null,
          variants: [],
          liveRunId: "r1",
        }}
        run={hiddenRun() as unknown as RunActivityDTO}
        readOnly
      />,
    );
    expect(screen.getByText(LINE)).toBeInTheDocument();
  });
});

describe("a withheld turn of a person", () => {
  it("shows the sentence and nothing to edit", () => {
    show(
      <UserTurn
        turn={{
          kind: "user",
          key: "k",
          message: message({ id: "u1", role: "user", runId: null, replyToId: null }),
        }}
        viewerMemberId="me"
        canEdit
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByText(LINE)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Bearbeiten/ })).toBeNull();
  });
});

describe("a chat whose newest answer is withheld", () => {
  function session(messages: ChatMessageDTO[]) {
    answers = {
      "/chat/sessions/s": {
        id: "s",
        agentId: "a",
        title: "",
        createdAt: "",
        lastMessageAt: null,
        modelOverrideId: null,
        kind: "chat",
        activeRuns: [],
        readOnly: false,
        pendingQuestion: null,
        taskId: null,
        pinnedRefs: [],
        projectId: null,
        pinned: false,
        currentLeafId: null,
      },
      "/chat/sessions/s/messages": messages,
      "/chat/sessions/s/runs/r1": hiddenRun({ contentHidden: messages[1].contentHidden }),
      "/me": { memberId: "me" },
    };
    show(<Conversation agentId="a" sessionId="s" onSessionChange={vi.fn()} variant="full" />);
  }
  const asked = message({
    id: "u1",
    role: "user",
    content: "Was ist offen?",
    runId: null,
    replyToId: null,
    authorMemberId: "me",
    contentHidden: false,
  });

  it("offers no next steps built on it", async () => {
    session([asked, message()]);
    expect(await screen.findByText(LINE)).toBeInTheDocument();
    await waitFor(() => expect(getMock).toHaveBeenCalledWith("/chat/sessions/s/runs/r1"));
    expect(screen.queryByRole("button", { name: "Das zusammenfassen" })).toBeNull();
  });

  it("offers them under one that is shown", async () => {
    session([asked, message({ content: "Drei Rechnungen.", contentHidden: false })]);
    expect(await screen.findByRole("button", { name: "Das zusammenfassen" })).toBeInTheDocument();
  });
});

describe("a refusal without a login to connect", () => {
  const YOURS = "Dafür fehlt dir der Zugriff.";
  const THE_RUNS = "Dafür fehlt diesem Lauf der Zugriff.";
  const odoo = { integration: "odoo", provider: null, label: "Odoo", reason: "own_login_needed" };
  const refused = (over: Record<string, unknown> = {}) =>
    hiddenRun({ contentHidden: false, accessRefused: true, loginIsYours: true, ...over });

  function inTheChat(over: Record<string, unknown> = {}) {
    show(
      <AssistantTurn
        sessionId="s"
        turn={{
          kind: "assistant",
          key: "k",
          replyToId: "u1",
          variants: [message({ contentHidden: false })],
          liveRunId: null,
        }}
        run={refused(over) as unknown as RunActivityDTO}
      />,
    );
  }
  async function onTheRunPage(over: Record<string, unknown> = {}) {
    answers = { "/runs/r1": refused(over), "/activity?limit=50&agentId=a": [] };
    show(<LiveLog agentId="a" runId="r1" onOpenVersions={vi.fn()} />);
    await screen.findByText(/Noch keine Tool-Aufrufe/);
  }

  it("tells the person whose rights were asked, in the chat and on the run", async () => {
    inTheChat();
    expect(screen.getByText(YOURS)).toBeInTheDocument();
    // Not that no answer came: this is why.
    expect(screen.queryByText(NO_ANSWER)).toBeNull();
    await onTheRunPage();
    expect(screen.getAllByText(YOURS)).toHaveLength(2);
    expect(screen.queryByRole("link", { name: /verbinden/i })).toBeNull();
  });

  it("tells anybody else that the run has none", async () => {
    inTheChat({ loginIsYours: false });
    expect(screen.getByText(THE_RUNS)).toBeInTheDocument();
    await onTheRunPage({ loginIsYours: false });
    expect(screen.getAllByText(THE_RUNS)).toHaveLength(2);
    expect(screen.queryByText(YOURS)).toBeNull();
  });

  it("says that an approved action was not carried out, and why", async () => {
    const CHANGED = /inzwischen umbenannt oder entfernt.*neu gestartet werden/;
    inTheChat({ accessRefused: false, systemChanged: true });
    expect(screen.getByText(CHANGED)).toBeInTheDocument();
    expect(screen.queryByText(NO_ANSWER)).toBeNull();
    await onTheRunPage({ accessRefused: false, systemChanged: true });
    expect(screen.getAllByText(CHANGED)).toHaveLength(2);
  });

  it("does not repeat what the line with the login says", async () => {
    inTheChat({ connectionRequired: odoo });
    await onTheRunPage({ connectionRequired: odoo });
    expect(screen.getAllByText(/Verbinde deinen eigenen Login für Odoo/)).toHaveLength(2);
    expect(screen.queryByText(YOURS)).toBeNull();
  });

  it("stays beside a connection that is missing for another reason", () => {
    inTheChat({ connectionRequired: { ...odoo, reason: "needs_reauth" } });
    expect(screen.getByText(/ist abgelaufen/)).toBeInTheDocument();
    expect(screen.getByText(YOURS)).toBeInTheDocument();
  });

  it("speaks English too", () => {
    window.localStorage.setItem("oc8-lang", "en");
    inTheChat();
    expect(screen.getByText("You don't have access to this.")).toBeInTheDocument();
    inTheChat({ loginIsYours: false });
    expect(screen.getByText("This run has no access to this.")).toBeInTheDocument();
  });
});

describe("a withheld run that waits for an answer", () => {
  const OPEN = "Eine Frage ist offen. Du beantwortest sie in „Meine Arbeit“.";
  const question = {
    id: "c1",
    runId: "r1",
    agentId: "a",
    departmentId: "d1",
    question: "Welche Rechnung?",
    status: "open",
    createdAt: "2026-12-20T09:00:00Z",
    mayAnswer: true,
  };
  async function open(over: Record<string, unknown>, run: Record<string, unknown> = {}) {
    answers = {
      "/runs/r1": hiddenRun({ state: "waiting_for_input", mayAnswer: true, ...run }),
      "/activity?limit=50&agentId=a": [],
      "/clarifications?status=open": [question],
      ...over,
    };
    show(<LiveLog agentId="a" runId="r1" onOpenVersions={vi.fn()} />);
    expect(await screen.findByText(LINE)).toBeInTheDocument();
  }

  it("points to My work, without the question", async () => {
    await open({});
    expect(await screen.findByText(OPEN)).toBeInTheDocument();
    expect(screen.queryByText(/Welche Rechnung/)).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it.each([
    ["My work does not list it", { "/clarifications?status=open": [] }],
    [
      "My work lists another run's question",
      { "/clarifications?status=open": [{ ...question, runId: "r2" }] },
    ],
    [
      "My work shows it to read only",
      { "/clarifications?status=open": [{ ...question, mayAnswer: false }] },
    ],
  ])("does not when %s", async (_why, over) => {
    await open(over);
    await waitFor(() => expect(getMock).toHaveBeenCalledWith("/clarifications?status=open"));
    await new Promise((done) => setTimeout(done, 20));
    expect(screen.queryByText(OPEN)).toBeNull();
  });

  it("asks nothing of My work once the run goes on", async () => {
    await open({}, { state: "running" });
    expect(getMock).not.toHaveBeenCalledWith("/clarifications?status=open");
  });
});

describe("a withheld run in the lists", () => {
  it("keeps its steps and time in a timeline, and opens nothing", () => {
    show(<RunStepTimeline run={hiddenRun() as never} defaultOpen />);
    expect(screen.getByText(/3 Schritte/)).toBeInTheDocument();
    expect(screen.getByText(LINE)).toBeInTheDocument();
    expect(screen.queryByText(/keine Einzelschritte/)).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("on the dashboard", async () => {
    answers = { "/runs?limit=4": [hiddenRun()], "/activity?limit=8": [] };
    show(<ActivityWidget config={{}} onConfigChange={vi.fn()} />);
    expect(await screen.findByText(LINE)).toBeInTheDocument();
  });

  it("on the activity page, also when it failed", async () => {
    answers = {
      "/runs/r1": hiddenRun({ state: "failed" }),
      "/activity": [],
      "/agents?page=1&pageSize=200": { items: [], totalCount: 0 },
    };
    show(<ActivityPage runId="r1" />);
    expect(await screen.findByText(LINE)).toBeInTheDocument();
    expect(screen.queryByTestId("run-failure-reason")).toBeNull();
  });

  it.each([
    ["nothing", 1],
    ["given", 0],
  ])("on the activity page, with what became of its thing: %s", async (thing, times) => {
    answers = {
      "/runs/r1": hiddenRun({ thing }),
      "/activity": [],
      "/agents?page=1&pageSize=200": { items: [], totalCount: 0 },
    };
    show(<ActivityPage runId="r1" />);
    expect(await screen.findByText(LINE)).toBeInTheDocument();
    expect(screen.queryAllByText(/ohne den Eintrag aus der Firmenübersicht/)).toHaveLength(times);
  });

  it("in the run history, closed and open", async () => {
    answers = {
      "/agents/a/runs?limit=20&offset=0": {
        items: [
          {
            id: "r1",
            agentId: "a",
            state: "done",
            source: "manual",
            createdAt: "2026-12-20T09:00:00Z",
            startedAt: null,
            finishedAt: null,
            durationMs: 100,
            steps: 1,
            taskExcerpt: null,
            outputExcerpt: null,
            failureReason: null,
            contentHidden: true,
          },
        ],
        totalCount: 1,
      },
      "/runs/r1": hiddenRun(),
    };
    show(<AgentRunHistory agentId="a" onOpenVersions={vi.fn()} />);
    const row = await screen.findByTestId("run-history-row");
    expect(within(row).getAllByText(LINE)).toHaveLength(1);
    fireEvent.click(within(row).getByRole("button"));
    await waitFor(() => expect(within(row).getAllByText(LINE)).toHaveLength(2));
    expect(within(row).queryByText(/Noch keine Tool-Aufrufe/)).toBeNull();
  });

  it("in the live log, with no question to answer blindly", async () => {
    answers = {
      "/runs/r1": hiddenRun({ state: "waiting_for_input", mayAnswer: true, stopVia: "cancel" }),
      "/activity?limit=50&agentId=a": [],
    };
    show(<LiveLog agentId="a" runId="r1" onOpenVersions={vi.fn()} />);
    expect(await screen.findByText(LINE)).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("in a batch", async () => {
    const row = {
      status: "done",
      error: null,
      runId: null,
      waitingFor: null,
      waitingOnId: null,
      attempts: 1,
      tokens: 1,
    };
    getMock.mockImplementation((url: string) => {
      if (url === "/me") return Promise.resolve({ memberId: "m9" });
      if (url.includes("/rows"))
        return Promise.resolve({
          items: [
            { ...row, index: 1, input: {}, result: null, contentHidden: true },
            { ...row, index: 2, input: { Name: "Acme" }, result: { Summary: "ok" } },
          ],
          totalCount: 2,
        });
      return Promise.resolve({
        id: "b1",
        agentId: "a",
        name: "Leads",
        instruction: "",
        status: "done",
        pauseReason: null,
        columns: ["Name"],
        resultColumns: [{ name: "Summary", description: "" }],
        tokenCap: 10,
        tokensUsed: 1,
        rehearsalTokens: 0,
        counts: { pending: 0, running: 0, waiting: 0, done: 2, failed: 0, skipped: 0 },
        rowCount: 2,
        versionNo: 1,
        currentVersionNo: 1,
        createdBy: { id: "m1", name: "Ada" },
        mayControl: false,
        mayResume: false,
        mayEdit: false,
        createdAt: "2026-12-20T09:00:00Z",
        startedAt: null,
        finishedAt: null,
        preview: [],
        flowRunId: "f1",
        hasSource: false,
      });
    });
    show(<AgentBatchDetail agentId="a" batchId="b1" onBack={vi.fn()} onContinue={vi.fn()} />);
    expect(await screen.findByText("Acme")).toBeInTheDocument();
    expect(screen.getAllByText(LINE)).toHaveLength(1);
  });

  it("in a handoff, which shows no empty payload", async () => {
    getMock.mockImplementation((url: string) =>
      Promise.resolve(
        url.startsWith("/handoffs")
          ? [
              {
                id: "h1",
                handoffTypeId: "t",
                type: "invoice",
                sourceDepartmentId: "d1",
                targetDepartmentId: "d2",
                sourceDept: "Vertrieb",
                targetDept: "Buchhaltung",
                status: "accepted",
                gate: "auto",
                payload: {},
                createdBy: "x",
                createdByName: "Nora",
                createdAt: "2026-12-20T09:00:00Z",
                contentHidden: true,
              },
            ]
          : [],
      ),
    );
    const Page = HandoffsRoute.options.component as () => ReactElement;
    show(<Page />);
    fireEvent.click(await screen.findByText("invoice"));
    expect(await screen.findByText(LINE)).toBeInTheDocument();
  });
});
