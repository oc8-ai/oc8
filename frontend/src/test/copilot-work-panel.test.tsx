import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({
  setState: vi.fn(),
  endFollowup: vi.fn(),
  deleteNote: vi.fn(),
  updateNote: vi.fn(),
  restoreNote: vi.fn(),
  acceptNote: vi.fn(),
  rejectNote: vi.fn(),
  pause: vi.fn(),
  resume: vi.fn(),
  cancelRun: vi.fn(),
  agentId: "agent-1" as string | undefined,
  cron: "0 9 * * *",
  followupEnabled: true,
  stopVia: "cancel" as string | null,
  lastSkipReason: null as string | null,
}));

vi.mock("@/lib/hooks-copilot", () => ({
  copilotKeys: { delegations: ["copilot", "delegations"] },
  useCopilotProfile: () => ({
    data: {
      displayName: "Copilot",
      avatar: { shape: "round", color: "indigo" },
      pausedAt: null,
      status: "ready",
      activeCount: 0,
      agentId: m.agentId,
    },
  }),
  usePauseCopilot: () => ({ mutate: m.pause, isPending: false }),
  useResumeCopilot: () => ({ mutate: m.resume, isPending: false }),
  useResponsibilities: () => ({
    data: [
      {
        id: "r1",
        title: "Watch the invoice",
        goal: "Tell me when it is paid",
        state: "active",
        nextStep: "Check the bank feed",
        notifyRule: "risks_and_decisions",
        originChannel: null,
        lastUpdateAt: null,
        createdAt: "2026-10-01T00:00:00Z",
        chatSessionId: "s1",
      },
    ],
  }),
  useSetResponsibilityState: () => ({ mutate: m.setState, isPending: false }),
  useFollowups: () => ({
    data: [
      {
        id: "f1",
        responsibilityId: "r1",
        responsibilityTitle: "Watch the invoice",
        kind: "cron",
        cronExpression: m.cron,
        timezone: "Europe/Berlin",
        nextRunAt: "2026-10-05T07:00:00Z",
        endsAt: "2026-11-01T00:00:00Z",
        enabled: m.followupEnabled,
        lastSkipReason: m.lastSkipReason,
      },
    ],
  }),
  useEndFollowup: () => ({ mutate: m.endFollowup, isPending: false }),
  useCopilotDelegations: () => ({
    data: [
      {
        id: "run-1",
        agentId: "x",
        state: "running",
        steps: 1,
        toolCalls: [],
        stopVia: m.stopVia,
      },
    ],
  }),
  useCopilotNotes: () => ({
    data: [
      { id: "n1", content: "Prefers short answers", createdAt: "2026-10-01T00:00:00Z" },
      {
        id: "n2",
        content: "Confirm the meeting room before booking.",
        createdAt: "2026-10-02T00:00:00Z",
        origin: "learned",
        status: "approved",
        archived: false,
      },
      {
        id: "n3",
        content: "Ask before sending mail on my behalf.",
        createdAt: "2026-10-03T00:00:00Z",
        origin: "learned",
        status: "pending",
        archived: false,
      },
      {
        id: "n4",
        content: "Uses the old calendar.",
        createdAt: "2026-09-01T00:00:00Z",
        origin: "agent",
        status: "approved",
        archived: true,
      },
    ],
    isLoading: false,
  }),
  useDeleteCopilotNote: () => ({ mutate: m.deleteNote, isPending: false }),
  useUpdateCopilotNote: () => ({ mutateAsync: m.updateNote, isPending: false }),
  useCopilotNoteAction: (action: "restore" | "accept" | "reject") => ({
    mutate: { restore: m.restoreNote, accept: m.acceptNote, reject: m.rejectNote }[action],
    isPending: false,
  }),
}));

vi.mock("@/lib/hooks", () => ({
  useCancelRun: (_runId: string, via?: string | null) => ({
    mutate: (...args: unknown[]) => m.cancelRun(...args, via),
    isPending: false,
  }),
}));

vi.mock("@/components/run-step-timeline", () => ({
  RunStepTimeline: ({ variant }: { variant?: string }) => (
    <div data-testid="timeline" data-variant={variant ?? "list"} />
  ),
}));

vi.mock("@/components/dashboard/widgets/needs-me-widget", () => ({
  // The dashboard tile (wrapper) adds a title; the bare body does not.
  NeedsMeWidget: ({ agentId }: { agentId?: string }) => (
    <div data-testid="needs-me">
      <span>Waiting on me</span>
      {agentId}
    </div>
  ),
  NeedsMeWidgetBody: ({ agentId }: { agentId?: string }) => (
    <div data-testid="needs-me">{agentId}</div>
  ),
}));

import { CopilotPersonaHeader } from "@/components/copilot-persona";
import { CopilotWorkPanel } from "@/components/copilot-work-panel";
import { isWorkPanelTab } from "@/components/copilot-work-rail";

function wrap(ui: React.ReactNode) {
  return render(<QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>);
}

function openTab(name: RegExp) {
  fireEvent.mouseDown(screen.getByRole("tab", { name }), { button: 0 });
}

beforeEach(() => {
  vi.clearAllMocks();
  m.agentId = "agent-1";
  m.cron = "0 9 * * *";
  m.followupEnabled = true;
  m.stopVia = "cancel";
  m.lastSkipReason = null;
});

describe("CopilotWorkPanel", () => {
  it("activity tab shows the responsibility and pauses / completes it", () => {
    wrap(<CopilotWorkPanel />);
    expect(screen.getByText("Watch the invoice")).toBeInTheDocument();
    expect(screen.getByText("Tell me when it is paid")).toBeInTheDocument();
    expect(screen.getByText(/Check the bank feed/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    expect(m.setState).toHaveBeenCalledWith({ id: "r1", state: "paused" });
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(m.setState).toHaveBeenCalledWith({ id: "r1", state: "done" });
  });

  it("scheduled tab shows zone and end, and ends the schedule", () => {
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText(/Europe\/Berlin/)).toBeInTheDocument();
    expect(screen.getByText(/Ends:/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "End schedule" }));
    expect(m.endFollowup).toHaveBeenCalledWith("f1");
  });

  it("says a follow-up was skipped because the organisation is not active", () => {
    m.followupEnabled = false;
    m.lastSkipReason = "tenant_inactive";
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText("Skipped: the organisation is not active")).toBeInTheDocument();
  });

  it("names the weekday of a weekly schedule, and falls back to the raw cron", () => {
    m.cron = "30 8 * * 1";
    const { unmount } = wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText("Weekly on Monday at 08:30")).toBeInTheDocument();
    unmount();
    m.cron = "30 8 * * 1,3";
    wrap(<CopilotWorkPanel />);
    openTab(/scheduled/i);
    expect(screen.getByText("30 8 * * 1,3")).toBeInTheDocument();
  });

  it("the three stop controls call three different things", () => {
    wrap(
      <>
        <CopilotPersonaHeader variant="page" />
        <CopilotWorkPanel />
      </>,
    );
    // Page pause (header) -- the panel's own "Pause" is per-responsibility.
    fireEvent.click(screen.getAllByRole("button", { name: "Pause" })[0]);
    expect(m.pause).toHaveBeenCalledTimes(1);
    expect(m.cancelRun).not.toHaveBeenCalled();
    expect(m.endFollowup).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(m.cancelRun).toHaveBeenCalledTimes(1);
    expect(m.pause).toHaveBeenCalledTimes(1);
    expect(m.endFollowup).not.toHaveBeenCalled();

    openTab(/scheduled/i);
    fireEvent.click(screen.getByRole("button", { name: "End schedule" }));
    expect(m.endFollowup).toHaveBeenCalledTimes(1);
    expect(m.pause).toHaveBeenCalledTimes(1);
    expect(m.cancelRun).toHaveBeenCalledTimes(1);
    expect(m.setState).not.toHaveBeenCalled();
  });

  it("shows a delegated run as plain-word step cards, numbers behind Details", () => {
    wrap(<CopilotWorkPanel />);
    // The cards variant: one card per step, token counts in its Details row
    // (run-step-timeline.test.tsx covers what the variant renders).
    expect(screen.getByTestId("timeline")).toHaveAttribute("data-variant", "cards");
    expect(screen.queryByText(/Eingabe|budget/i)).toBeNull();
  });

  it("waiting tab scopes the queue to the Copilot agent", () => {
    wrap(<CopilotWorkPanel />);
    openTab(/waiting/i);
    expect(screen.getByTestId("needs-me")).toHaveTextContent("agent-1");
    // Only the dashboard tile carries the "Waiting on me" title.
    expect(screen.queryByText("Waiting on me")).toBeNull();
  });

  it("opens on the tab a link asks for (a lesson's notification: Notes)", () => {
    wrap(<CopilotWorkPanel initialTab="notes" />);
    expect(screen.getByRole("tab", { name: /notes/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText(/Only you can see them/)).toBeInTheDocument();
    expect(isWorkPanelTab("notes")).toBe(true);
    expect(isWorkPanelTab("memory")).toBe(false);
    expect(isWorkPanelTab(["notes"])).toBe(false);
  });

  it("notes tab deletes a note", () => {
    wrap(<CopilotWorkPanel />);
    openTab(/notes/i);
    expect(screen.getByText(/Only you can see them/)).toBeInTheDocument();
    const first = screen.getByText("Prefers short answers").closest("li") as HTMLElement;
    fireEvent.click(within(first).getByRole("button", { name: "Delete" }));
    expect(m.deleteNote).toHaveBeenCalledWith("n1", expect.anything());
  });

  it("notes tab marks learned notes and lets the member decide a proposal", () => {
    // The note's buttons wait while its action runs; this one is done at once.
    m.acceptNote.mockImplementation((_id: string, o: { onSettled: () => void }) => o.onSettled());
    wrap(<CopilotWorkPanel />);
    openTab(/notes/i);
    const learned = screen
      .getByText("Confirm the meeting room before booking.")
      .closest("li") as HTMLElement;
    expect(within(learned).getByText("Learned")).toBeInTheDocument();
    const proposals = screen.getByRole("region", { name: "Proposals" });
    expect(
      within(proposals).getByText("Ask before sending mail on my behalf."),
    ).toBeInTheDocument();
    fireEvent.click(within(proposals).getByRole("button", { name: "Accept" }));
    expect(m.acceptNote).toHaveBeenCalledWith("n3", expect.anything());
    fireEvent.click(within(proposals).getByRole("button", { name: "Discard" }));
    expect(m.rejectNote).toHaveBeenCalledWith("n3", expect.anything());
  });

  it("notes tab rewords a note and restores an archived one", () => {
    m.updateNote.mockResolvedValue(undefined);
    wrap(<CopilotWorkPanel />);
    openTab(/notes/i);
    expect(screen.queryByText("Uses the old calendar.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Archived/ }));
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(m.restoreNote).toHaveBeenCalledWith("n4", expect.anything());

    const first = screen.getByText("Prefers short answers").closest("li") as HTMLElement;
    fireEvent.click(within(first).getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Prefers bullet points" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(m.updateNote).toHaveBeenCalledWith({ id: "n1", content: "Prefers bullet points" });
  });

  it("waiting tab never renders the unscoped queue before the profile is known", () => {
    m.agentId = undefined;
    wrap(<CopilotWorkPanel />);
    openTab(/waiting/i);
    expect(screen.queryByTestId("needs-me")).toBeNull();
  });

  it("cancelling a responsibility asks first, then calls the mutation once", async () => {
    wrap(<CopilotWorkPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(m.setState).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Cancel responsibility" }));
    expect(m.setState).toHaveBeenCalledTimes(1);
    expect(m.setState).toHaveBeenCalledWith({ id: "r1", state: "cancelled" });
  });

  it("stops a delegated run through the door the server names", () => {
    m.stopVia = "stop";
    wrap(<CopilotWorkPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(m.cancelRun).toHaveBeenCalledWith(undefined, expect.anything(), "stop");
  });

  it("offers no Stop for a delegated run the member may not stop", () => {
    m.stopVia = null;
    wrap(<CopilotWorkPanel />);
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  });

  it("a successful run Stop refreshes the delegations list", () => {
    const qc = new QueryClient();
    const spy = vi.spyOn(qc, "invalidateQueries");
    m.cancelRun.mockImplementation((_v: unknown, o: { onSuccess: () => void }) => o.onSuccess());
    render(
      <QueryClientProvider client={qc}>
        <CopilotWorkPanel />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(spy).toHaveBeenCalledWith({ queryKey: ["copilot", "delegations"] });
  });
});
